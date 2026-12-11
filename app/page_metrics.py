"""Production page reads over the same node deltas used by BI, without source scans."""
from collections import Counter, defaultdict

from fastapi import HTTPException
from sqlalchemy import case, func, select, tuple_

from .bi_models import (BIIdentityMonth, BIInventory, BIInventoryCapacity, BIInventoryCapacityState,
                        BIProjectionState, BIUploadDay)
from .config import get_settings
from .db import EmployeeOrgMonth, Workspace


def enabled():
    s = get_settings()
    return s.metadata_only and not s.demo_mode


def ready(db):
    from .metrics import primary_snapshot_id
    state = db.get(BIProjectionState, 1)
    if not state or not state.seed_complete or state.baseline_id != primary_snapshot_id(db):
        raise HTTPException(503, "增量统计尚未就绪，请稍后重试。")
    return state


def spaces(db):
    from .service import workspace_name_is_ignored
    s = get_settings()
    return {w.workspace_id: w for w in db.scalars(select(Workspace).where(Workspace.is_active.is_(True)))
            if not workspace_name_is_ignored(s, w.name)}


def collect(db):
    from .metrics import PERSON_DAY_BULK_MIN, robot_ids
    ready(db)
    ids = spaces(db)
    totals = dict(db.execute(select(BIInventory.workspace_id, BIInventory.file_count).where(BIInventory.workspace_id.in_(ids))).all())
    typed = [(r.workspace_id, r.identity_kind, r.source_key, r.day, r.file_count)
             for r in db.scalars(select(BIUploadDay).where(BIUploadDay.workspace_id.in_(ids)))]
    joint, persons, space_months = Counter(), Counter(), defaultdict(Counter)
    for ws, kind, who, day, count in typed:
        if day:
            joint[ws, who, day] += count
            persons[who, day] += count
            space_months[ws][day[:7]] += count
    monthly, bulk, robots = Counter(), Counter(), robot_ids()
    for (who, day), count in persons.items():
        monthly[day[:7]] += count
        if who in robots or bool(who) and count >= PERSON_DAY_BULK_MIN:
            bulk[day[:7]] += count
    return {"total_files": sum(totals.values()), "monthly": dict(monthly), "bulk_by_month": dict(bulk),
            "creator_day": dict(persons), "workspace_creator_day": dict(joint), "robots": robots,
            "space_totals": totals, "space_months": {k: dict(v) for k, v in space_months.items()}, "typed_rows": typed}


def counts(db):
    ready(db)
    return dict(db.execute(select(BIInventory.workspace_id, BIInventory.file_count)).all())


def dashboard_filter_options(db, query, month='', scope='', levels=None):
    """Find filter targets in the directory and workspace registry only."""
    from .service import workspace_level, workspace_level_selected, workspace_name_is_ignored

    if not query:
        return []
    search = query.lower()
    settings = get_settings()
    org = EmployeeOrgMonth
    month_limit = (org.month <= month,) if month else ()
    directory_month = db.scalar(select(func.max(org.month)).where(org.details_ready.is_(True), *month_limit))
    directory = (org.month == directory_month, org.details_ready.is_(True))
    members = set(db.scalars(select(org.department_name).where(*directory, org.is_rd_system.is_(True)).distinct())) if scope else None
    options = defaultdict(list)
    owners = set()
    for key, name, owner in db.execute(select(Workspace.workspace_id, Workspace.name, Workspace.owner_department_name)
                                      .where(Workspace.is_active.is_(True))):
        if (not workspace_level_selected(workspace_level(name), levels, scope)
                or workspace_name_is_ignored(settings, name) or members is not None and owner not in members):
            continue
        if search in name.lower():
            options['workspace'].append({'kind': 'workspace', 'id': key, 'label': name, 'department': owner})
        if owner and search in owner.lower():
            owners.add(owner)
    options['owner'] = [{'kind': 'owner', 'label': name} for name in owners]

    def rank(value):
        label = value['label'].lower()
        return (0 if label == search else 1 if label.startswith(search) else 2,
                label, value.get('department', ''), value.get('group', ''), value.get('id', ''))

    if directory_month:
        for kind, field, fields in (
            ('person', org.employee_name, (org.employee_name, org.department_name, org.biz_group_name, org.employee_key)),
            ('department', org.department_name, (org.department_name,)),
            ('group', org.biz_group_name, (org.biz_group_name, org.department_name)),
        ):
            folded = func.lower(field)
            relevance = case((folded == search, 0), (folded.startswith(search, autoescape=True), 1), else_=2)
            rows = db.execute(select(*fields).where(*directory, field != '', folded.contains(search, autoescape=True))
                              .group_by(*fields).order_by(relevance, *fields).limit(5))
            for row in rows:
                option = dict(zip(('label', 'department', 'group', 'id'), row))
                options[kind].append({'kind': kind, **option})
    return sorted((item for items in options.values() for item in sorted(items, key=rank)[:5]), key=rank)


def knowledge_inventory(db, scope='', levels=None):
    from .service import workspace_level, workspace_level_selected

    projection = ready(db)
    workspaces = {}
    for key, workspace in spaces(db).items():
        level = workspace_level(workspace.name)
        if workspace_level_selected(level, levels, scope):
            workspaces[key] = (workspace, level)
    departments = {}
    if scope == 'rd_system':
        org = EmployeeOrgMonth
        month = db.scalar(select(func.max(org.month)).where(org.details_ready.is_(True), org.is_rd_system.is_(True)))
        members = db.scalars(select(org.department_name).where(org.month == month, org.details_ready.is_(True),
                            org.is_rd_system.is_(True), org.department_name != '').distinct()).all()
        if not members:
            raise HTTPException(503, '研发部门归属尚未就绪，请稍后重试。')
        departments = {name: [] for name in sorted(members)}
        workspaces = {key: (workspace, level) for key, (workspace, level) in workspaces.items()
                      if workspace.owner_department_name in departments}
    state = db.get(BIInventoryCapacityState, 1)
    capacity_ready = bool(state and state.complete and state.baseline_id == projection.baseline_id)
    rows = db.execute(select(Workspace.workspace_id, BIInventory.file_count, BIInventoryCapacity.known_count,
                             BIInventoryCapacity.size_bytes)
                      .outerjoin(BIInventory, BIInventory.workspace_id == Workspace.workspace_id)
                      .outerjoin(BIInventoryCapacity, BIInventoryCapacity.workspace_id == Workspace.workspace_id)
                      .where(Workspace.workspace_id.in_(workspaces))).all()
    personal = []
    for key, files, known, size in rows:
        workspace, level = workspaces[key]
        library = {'id': key, 'name': workspace.name, 'files': files or 0, 'known': known or 0,
                   'bytes': str(size or 0) if known or not files else None}
        if level == 'I' and levels is not None:
            personal.append(library)
            continue
        department = workspace.owner_department_name.strip()
        if department in ('未映射', '未登记归属'):
            department = ''
        departments.setdefault(department, []).append(library)
    groups = [{'id': name, 'name': name or '未登记归属', 'libraries': libraries}
              for name, libraries in departments.items()]
    if personal:
        groups.append({'id': 'level:I', 'name': '个人知识库', 'libraries': personal})
    return {'capacity_ready': capacity_ready, 'departments': groups}


def rd_dashboard_progress(db, year, month):
    import json
    from .bi_models import BIStatPartition
    from .bi_push_contract import RD_PREFIX

    prior = [f'{year - 1}-{number:02d}' for number in range(1, 13)]
    current = [f'{year}-{number:02d}' for number in range(1, month + 1)]
    rows = db.execute(select(BIStatPartition.partition_key, BIStatPartition.payload_json)
                      .where(BIStatPartition.partition_key.in_([RD_PREFIX + m for m in prior + current])))
    uploaded = {key[len(RD_PREFIX):]: json.loads(payload)['uploadedFileCount'] for key, payload in rows}
    baseline = sum(uploaded[m] for m in prior) if all(m in uploaded for m in prior) else None
    total = sum(uploaded[m] for m in current) if all(m in uploaded for m in current) else None
    return {'year': year, 'baseline': baseline, 'current': total, 'target': 500,
            'rate': round(total * 100 / baseline, 2) if baseline and total is not None else None}


def person_lookup(db, rows=None):
    from .metrics import robot_ids
    if rows is None:
        from .metrics import collected
        rows = collected(db)['typed_rows']
    wanted = list({(day[:7], kind, source) for _, kind, source, day, _ in rows if day})
    identities, orgs = {}, {}
    for offset in range(0, len(wanted), 500):
        for r in db.execute(select(BIIdentityMonth.month, BIIdentityMonth.identity_kind, BIIdentityMonth.source_key,
                BIIdentityMonth.employee_key, BIIdentityMonth.resolve_status, BIIdentityMonth.include_official,
                BIIdentityMonth.directory_version, BIIdentityMonth.policy_version).where(
                tuple_(BIIdentityMonth.month, BIIdentityMonth.identity_kind, BIIdentityMonth.source_key).in_(wanted[offset:offset+500]))):
            identities[r.month, r.identity_kind, r.source_key] = r
    keys = list({(r.month, r.employee_key) for r in identities.values() if r.employee_key})
    for offset in range(0, len(keys), 500):
        for r in db.execute(select(EmployeeOrgMonth.month, EmployeeOrgMonth.employee_key, EmployeeOrgMonth.employee_name,
                EmployeeOrgMonth.department_name, EmployeeOrgMonth.biz_group_name, EmployeeOrgMonth.directory_version,
                EmployeeOrgMonth.policy_version, EmployeeOrgMonth.resolved_snapshot_month).where(tuple_(EmployeeOrgMonth.month, EmployeeOrgMonth.employee_key).in_(keys[offset:offset+500]))):
            orgs[r.month, r.employee_key] = r
    robots = robot_ids()
    def resolve(month, kind, source):
        identity = identities.get((month, kind, source))
        key = identity.employee_key if identity else ''
        org = orgs.get((month, key))
        robot = source in robots or bool(key) and key in robots
        official = bool(identity and identity.resolve_status == 'matched' and identity.include_official and key and org and not robot
                        and identity.directory_version == org.directory_version and identity.policy_version == org.policy_version)
        return {"user_id": key if official else f"unresolved:{kind}:{source}",
                "name": (org.employee_name or '未命名员工') if official else ('数字员工' if robot else '未映射'),
                "department_name": org.department_name if official else ('系统/机器人' if robot else '未映射'),
                "biz_group_name": org.biz_group_name if official else ('系统/机器人' if robot else '未映射'),
                "matched": official, "include_official": official, "is_robot": robot,
                "organization_month": month, "resolved_organization_month": org.resolved_snapshot_month if official else ''}
    return resolve


def person_rows(db, month='', user_id=''):
    from .metrics import collected
    rows = [r for r in collected(db)['typed_rows'] if r[3] and (not month or r[3].startswith(month))]
    if user_id:
        if user_id.startswith('unresolved:'):
            _, kind, source = user_id.split(':', 2)
            rows = [r for r in rows if r[1:3] == (kind, source)]
        else:
            keys = set(db.execute(select(BIIdentityMonth.month, BIIdentityMonth.identity_kind, BIIdentityMonth.source_key)
                                 .where(BIIdentityMonth.employee_key == user_id)).all())
            rows = [r for r in rows if (r[3][:7], r[1], r[2]) in keys]
    resolve = person_lookup(db, rows)
    for ws, kind, source, day, count in rows:
        if day:
            yield ws, day[:7], day, int(count), resolve(day[:7], kind, source)


def uploader_months(db):
    from .metrics import collected
    d = collected(db)
    monthly = sorted(d['monthly'].items())
    years = Counter()
    for m, n in monthly:
        years[m[:4]] += n
    return {"snapshot_id": ready(db).baseline_id, "months": [{"month": m, "total": n} for m, n in monthly],
            "yearly": dict(years), "total_files": d['total_files'],
            "uploader_count": len({p['user_id'] for _, _, _, _, p in person_rows(db) if p['matched']}),
            "workspace_count": len(d['space_totals'])}


def org_rollup(db, year='', month=''):
    period, departments = month or year, {}
    fallbacks = set()
    for ws, m, day, n, p in person_rows(db):
        if (not period or m.startswith(period)) and p['resolved_organization_month'] and p['resolved_organization_month'] != m:
            fallbacks.add((m, p['resolved_organization_month']))
        dept = departments.setdefault(p['department_name'], {"department_name": p['department_name'], 'stock': 0, 'delta': 0,
                'is_robot': p['is_robot'], 'people': set(), 'groups': {}})
        group = dept['groups'].setdefault(p['biz_group_name'], {"biz_group_name": p['biz_group_name'], 'stock': 0, 'delta': 0, 'people': {}})
        person = group['people'].setdefault(p['user_id'], {**p, 'stock': 0, 'delta': 0})
        for bucket in (dept, group, person):
            bucket['stock'] += n
            bucket['delta'] += n if not period or m.startswith(period) else 0
        dept['people'].add(p['user_id'])
    items = []
    for d in departments.values():
        d['uploaders'] = len(d.pop('people'))
        for g in d['groups'].values():
            g['uploaders'] = len(g['people'])
            g['people'] = sorted(g['people'].values(), key=lambda p: (-p['delta'], -p['stock']))
        d['groups'] = sorted(d['groups'].values(), key=lambda g: (-g['delta'], -g['stock']))
        items.append(d)
    return {'snapshot_id': ready(db).baseline_id, 'year': year, 'month': month,
            'items': sorted(items, key=lambda d: (-d['delta'], -d['stock'])),
            'organization_basis': 'bi_center_fact_month_v1',
            'organization_fallbacks': [{'month': m, 'resolved_month': r} for m, r in sorted(fallbacks)]}


def uploader_breakdown(db, user_id, year='', month=''):
    months, days, workspaces = Counter(), Counter(), Counter()
    names = spaces(db)
    display = None
    display_month = ''
    for ws, m, day, n, p in person_rows(db, user_id=user_id):
        if p['user_id'] != user_id:
            continue
        if (not (month or year) or m.startswith(month or year)) and m >= display_month:
            display, display_month = p, m
        months[m] += n
        if not (month or year) or m.startswith(month or year):
            workspaces[names[ws].name] += n
        if month and m == month:
            days[day] += n
    return {**(display or {'user_id': user_id, 'name': '未映射', 'matched': False, 'department_name': '未映射', 'biz_group_name': '未映射'}),
            'year': year, 'month': month, 'organization_month': display_month, 'snapshot_id': ready(db).baseline_id,
            'months': [{'month': m, 'count': n} for m, n in sorted(months.items())],
            'days': [{'day': d, 'count': n} for d, n in sorted(days.items())],
            'workspaces': [{'name': ws, 'files': n} for ws, n in workspaces.most_common(30)],
            'period_total': sum(workspaces.values()), 'all_total': sum(months.values())}


def uploaders(db, month='', exclude_unmatched=True, limit=50, department=''):
    people, totals = {}, Counter()
    for ws, m, day, n, p in person_rows(db, month=month):
        totals['total_files'] += n
        totals['robot_files' if p['is_robot'] else 'human_files' if p['matched'] else 'unmatched_files'] += n
        if exclude_unmatched and not p['matched'] or department and p['department_name'] != department:
            continue
        row = people.setdefault(p['user_id'], {**p, 'files': 0, 'spaces': set()})
        row['files'] += n
        row['spaces'].add(ws)
    for row in people.values():
        row['workspaces'] = len(row.pop('spaces'))
    return {'snapshot_id': ready(db).baseline_id, 'month': month, 'exclude_unmatched': exclude_unmatched,
            'items': sorted(people.values(), key=lambda p: -p['files'])[:limit], 'uploader_count': len(people),
            **{k: totals[k] for k in ['total_files', 'human_files', 'robot_files', 'unmatched_files']},
            'note': '正式人员按 bi_center 对应月份身份与组织归属；未映射数据单独展示。'}


def uploader_detail(db, user_id):
    result = uploader_breakdown(db, user_id)
    return {**result, 'top_workspaces': result['workspaces'][:10]}


def department_rollup(db, month=''):
    d = org_rollup(db, month=month)
    return {'month': month, 'items': [{'department_name': r['department_name'], 'files': r['delta'], 'uploaders': r['uploaders']} for r in d['items']]}


def increments_tree(db, year='', month='', department='', biz_group='', person='', scope='', group_by='',
                    owner_department='', workspace_id='', day='', include_scores=True, exact_org=False, levels=None):
    import json
    from .metrics import collected, distribution_key, distribution_rows, PERSON_DAY_BULK_MIN
    from .bi_models import BIFileFact
    from .db import ReviewInstance
    from .service import workspace_level, workspace_level_selected
    data, names = collected(db), spaces(db)
    names = {key: workspace for key, workspace in names.items()
             if workspace_level_selected(workspace_level(workspace.name), levels, scope)}
    rd = defaultdict(set)
    if scope == 'rd_system':
        for m, dept in db.execute(select(EmployeeOrgMonth.month, EmployeeOrgMonth.department_name).where(EmployeeOrgMonth.is_rd_system.is_(True)).distinct()):
            rd[m].add(dept)
    missing = set()
    def in_scope(ws, row_day):
        if (not row_day or month and not row_day.startswith(month) or year and not row_day.startswith(year)
                or ws not in names or workspace_id and ws != workspace_id):
            return False
        workspace = names[ws]
        if owner_department and (workspace.owner_department_name or '未登记归属') != owner_department:
            return False
        if scope == 'rd_system':
            if row_day[:7] not in rd:
                missing.add(row_day[:7])
                return False
            if workspace.owner_department_name not in rd[row_day[:7]]:
                return False
        return True
    selected_rows = [r for r in data['typed_rows'] if in_scope(r[0], r[3])]
    resolve = person_lookup(db, selected_rows) if group_by == 'uploader' or any((department, biz_group, person)) else None

    def matches_person(p, source):
        org_match = (department == p['department_name'] if exact_org else department in p['department_name'])
        group_match = (biz_group == (p['biz_group_name'] or '未分配业务组') if exact_org else biz_group in p['biz_group_name'])
        person_match = person == p['user_id'] if exact_org else person in (source, p['user_id']) or person in p['name']
        return not (department and not org_match or biz_group and not group_match
                    or person and not person_match)

    buckets, scores = defaultdict(lambda: [0, 0]), defaultdict(lambda: [0.0, 0])
    groups = defaultdict(lambda: [0, 0])
    length = 10 if month else 7 if year else 4
    for ws, kind, source, row_day, count in selected_rows:
        uploader = resolve(row_day[:7], kind, source) if resolve else None
        if uploader and not matches_person(uploader, source):
            continue
        bulk = count if source in data['robots'] or bool(source) and data['creator_day'].get((source, row_day), 0) >= PERSON_DAY_BULK_MIN else 0
        bucket = buckets[row_day[:length]]
        bucket[0] += count
        bucket[1] += bulk
        if group_by and (not day or row_day == day):
            group = groups[distribution_key(group_by, names[ws], uploader, department, biz_group, person, owner_department if exact_org else '')]
            group[0] += count
            group[1] += bulk
    # Only reviewed node primary keys, fetched in bounded batches. No document
    # inventory, attachment, body, or full file-fact scan is needed for daily scores.
    cursor = ''
    while include_scores:
        ids = list(db.scalars(select(ReviewInstance.node_id).where(ReviewInstance.review_scope == 'full_content', ReviewInstance.node_id > cursor)
                              .distinct().order_by(ReviewInstance.node_id).limit(500)))
        if not ids:
            break
        for payload in db.scalars(select(BIFileFact.projection_json).where(BIFileFact.node_id.in_(ids))):
            p = json.loads(payload)
            q = p.get('quality') if p else None
            if q and in_scope(p['workspaceId'], p['day']) and (not resolve or
                    matches_person(resolve(p['day'][:7], p['kind'], p['creator']), p['creator'])):
                value = scores[p['day'][:length]]
                value[0] += float(q['scoreSum'])
                value[1] += q['scoredDocumentCount']
        cursor = ids[-1]
    if missing:
        raise HTTPException(409, {'code': 'organization_scope_cache_missing', 'message': '对应月份的研发组织缓存尚未就绪。', 'missing_months': sorted(missing)})
    return {'level': 'day' if month else 'month' if year else 'year', 'year': year, 'month': month,
            'filter_label': ' / '.join(x for x in [owner_department, department, biz_group, person] if x), 'scope': scope,
            'day': day, 'group_by': group_by,
            'breakdown': distribution_rows(groups, bool(person or (exact_org and group_by == 'owner' and owner_department))),
            'scope_label': '研发体系七部门（知识库归属口径）' if scope == 'rd_system' else '全部部门',
            'person_day_bulk_min': PERSON_DAY_BULK_MIN,
            'rows': [{'key': k, 'total': n, 'bulk': b, 'routine': n-b,
                      'average_ai_score': round(scores[k][0]/scores[k][1], 1) if scores[k][1] else None,
                      'scored_documents': scores[k][1]} for k, (n, b) in sorted(buckets.items(), reverse=not (year or month))]}
