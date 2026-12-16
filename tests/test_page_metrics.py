import asyncio
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from app import bi_projection, metrics, page_metrics
from app.bi_models import BIIdentityMonth, BIInventoryCapacityState, BIDirtyScope
from app.bi_projection import seed_capacity_slice, seed_slice, project_dirty
from app.config import Settings
from app.db import Base, Document, EmployeeOrgMonth, HistoricalFileNode, HistoricalSnapshot, Workspace
from app.org_month_cache import prepare_month
from app.page_identity import prepare_slice


@pytest.fixture
def local(tmp_path, monkeypatch):
    bind = create_engine('sqlite:///' + str(tmp_path/'metrics.db'))
    Base.metadata.create_all(bind)
    sessions = sessionmaker(bind=bind, autoflush=False)
    # Other API tests set KG_DEMO_MODE during collection. These cases need the
    # production upload-day and effective-score projections even in a shared run.
    s = Settings(_env_file=None, demo_mode=False, metadata_only=True, content_extract_enabled=False)
    for module in (metrics, page_metrics, bi_projection):
        monkeypatch.setattr(module, 'get_settings', lambda: s)
    bi_projection.install_change_hooks()
    with sessions.begin() as db:
        db.add_all([Workspace(workspace_id='good', name='C-Synthetic', owner_department_name='New', metadata_confirmed_at=datetime.now(timezone.utc)),
                    Workspace(workspace_id='personal', name='I-Synthetic', metadata_confirmed_at=datetime.now(timezone.utc)),
                    HistoricalSnapshot(snapshot_id='synthetic-baseline', source='test', definition={'is_primary_baseline': True, 'creator_identity_kind': 'union_id'})])
        db.flush()
        db.add_all([HistoricalFileNode(snapshot_id='synthetic-baseline', node_id='base', workspace_id='good', node_type='file', creator_user_id='union-a', source_created_at='2026-10-31T18:00:00Z'),
                    Document(node_id='base', workspace_id='good', name='Synthetic', source_created_at='2026-01-01'),
                    Document(node_id='nov', workspace_id='good', name='Synthetic', source_created_at='2026-11-02', source_creator_kind='user_id', source_creator_key='user-x'),
                    Document(node_id='oct', workspace_id='good', name='Synthetic', source_created_at='2026-10-02', source_creator_kind='user_id', source_creator_key='user-x'),
                    Document(node_id='own', workspace_id='personal', name='Synthetic', source_created_at='2026-11-03', source_creator_kind='user_id', source_creator_key='user-personal')])
        for m, source, kind, employee, dept in [('2026-11','union-a','union_id','employee-a','New'),
            ('2026-11','user-x','user_id','employee-x','New'),('2026-10','user-x','user_id','employee-x','Old'),
            ('2026-11','user-personal','user_id','employee-personal','New')]:
            db.add(BIIdentityMonth(month=m, source_key=source, identity_kind=kind, employee_key=employee,
                   resolve_status='matched', include_official=True, directory_version='v', policy_version='p'))
            db.add(EmployeeOrgMonth(month=m, employee_key=employee, employee_name='Synthetic '+employee, department_name=dept,
                   biz_group_name='Synthetic group', directory_version='v', policy_version='p', details_ready=True, is_rd_system=True))
    while True:
        with sessions.begin() as db:
            if seed_slice(db)['complete']: break
    with sessions.begin() as db:
        project_dirty(db)
    metrics.invalidate_cache()
    yield sessions, bind
    metrics.invalidate_cache()
    bind.dispose()


def test_production_statistics_use_preaggregates_and_keep_cst_dedup(local):
    sessions, bind = local
    statements = []
    def record(conn, cursor, sql, *args): statements.append(sql.lower())
    event.listen(bind, 'before_cursor_execute', record)
    with sessions() as db:
        d = metrics.collected(db)
        assert d['total_files'] == 4 and d['monthly'] == {'2026-10': 1, '2026-11': 3}
        assert page_metrics.counts(db) == {'good': 3, 'personal': 1}
        org = metrics.org_rollup(db, month='2026-10')
        assert next(r for r in org['items'] if r['department_name']=='Old')['delta'] == 1
        person = metrics.uploader_breakdown(db, 'employee-x', month='2026-10')
        assert person['department_name'] == 'Old' and person['period_total'] == 1 and person['matched']
        assert metrics.uploaders(db, month='2026-11')['total_files'] == 3
        assert metrics.increments_tree(db, month='2026-11', scope='rd_system')['rows'][0]['key'] == '2026-11-01'
    event.remove(bind, 'before_cursor_execute', record)
    assert not any('from documents' in q or 'from historical_file_nodes' in q for q in statements)


def test_inventory_scope_capacity_checkpoint_and_size_only_deltas(local):
    sessions, bind = local
    with sessions.begin() as db:
        db.get(Workspace, 'personal').owner_department_name = 'New'
        table = Document.__table__
        db.execute(table.update().where(table.c.node_id == 'base').values(size=-1, size_bytes=3_000_000_012))
        db.get(Document, 'own').size = 256
        assert seed_capacity_slice(db, limit=1) is False
    with sessions.begin() as db:
        assert db.get(BIInventoryCapacityState, 1).cursor == 'base'
        assert page_metrics.knowledge_inventory(db)['capacity_ready'] is False
        assert page_metrics.knowledge_inventory(db, 'rd_system')['departments'][0]['libraries'][0]['bytes'] == '3000000012'
        assert project_dirty(db)['changedNodes'] == 0
    while True:
        with sessions.begin() as db:
            if seed_capacity_slice(db, limit=1):
                break
    statements = []
    def record(conn, cursor, sql, *args):
        statements.append(sql.lower())
    event.listen(bind, 'before_cursor_execute', record)
    try:
        with sessions() as db:
            assert seed_capacity_slice(db, limit=1) is True
            all_libraries = page_metrics.knowledge_inventory(db)
            rd = page_metrics.knowledge_inventory(db, 'rd_system')
    finally:
        event.remove(bind, 'before_cursor_execute', record)
    assert not any('from documents' in sql or 'from historical_file_nodes' in sql for sql in statements)
    assert all_libraries['capacity_ready'] and rd['capacity_ready']
    assert {row['id']: row['bytes'] for dept in all_libraries['departments'] for row in dept['libraries']} == {
        'good': '3000000012', 'personal': '256'}
    assert rd['departments'] == [{'id': 'New', 'name': 'New', 'libraries': [
        {'id': 'good', 'name': 'C-Synthetic', 'files': 3, 'known': 1, 'bytes': '3000000012'}]}]

    with sessions.begin() as db:
        db.get(Document, 'base').size = 0
        db.get(Document, 'nov').size = 512
    with sessions.begin() as db:
        assert project_dirty(db)['changedNodes'] == 0
    with sessions.begin() as db:
        db.get(Document, 'nov').is_deleted = True
    with sessions.begin() as db:
        assert project_dirty(db)['changedNodes'] == 1
        assert page_metrics.knowledge_inventory(db, 'rd_system')['departments'][0]['libraries'] == [
            {'id': 'good', 'name': 'C-Synthetic', 'files': 2, 'known': 0, 'bytes': None}]


def test_workspace_levels_filter_stock_increments_and_document_drill(local):
    from app.document_search import search
    sessions, _ = local
    with sessions.begin() as db:
        db.get(Workspace, 'personal').owner_department_name = 'New'
        db.get(Document, 'own').size = 256
        db.add(Workspace(workspace_id='unassigned', name='I-未登记', owner_department_name=''))
        db.flush()
        db.add(Document(node_id='unassigned-file', workspace_id='unassigned', name='个人资料', source_created_at='2026-11-03', size=512))
    with sessions.begin() as db:
        project_dirty(db)
    other_levels = 23
    personal_level = 8
    with sessions() as db:
        default_groups = page_metrics.knowledge_inventory(db, levels=other_levels)['departments']
        personal_groups = page_metrics.knowledge_inventory(db, levels=personal_level)['departments']
        rd_groups = page_metrics.knowledge_inventory(db, 'rd_system', other_levels | personal_level)['departments']
        assert [library['id'] for group in default_groups for library in group['libraries']] == ['good']
        assert len(personal_groups) == 1 and personal_groups[0]['name'] == '个人知识库'
        assert {library['id']: library['bytes'] for library in personal_groups[0]['libraries']} == {'personal': '256', 'unassigned': '512'}
        assert [library['id'] for group in rd_groups if group['name'] == '个人知识库' for library in group['libraries']] == ['personal']
        assert page_metrics.knowledge_inventory(db, levels=0)['departments'] == []

        totals = metrics.increments_tree(db, month='2026-11', scope='rd_system', levels=personal_level, include_scores=False)
        assert [row['total'] for row in totals['rows']] == [1]
        assert not metrics.increments_tree(db, month='2026-11', levels=0, include_scores=False)['rows']
        docs = search(db, query='', kind='file', workspace_id='', folder='', year='', month='2026-11', day='', date_from='', date_to='',
                      scope='rd_system', owner='', uploader_department='', biz_group='', employee='', uploader='', cursor='',
                      previous=False, limit=10, levels=personal_level)
        assert [row['node_id'] for row in docs['items']] == ['own']


def test_dashboard_filter_search_matches_chinese_names_in_the_selected_scope(local):
    sessions, bind = local
    with sessions.begin() as db:
        db.get(Workspace, 'good').name = 'C-工程资料'
        db.get(Workspace, 'good').owner_department_name = '工程研发部'
        db.get(Workspace, 'personal').name = 'I-工程笔记'
        db.get(Workspace, 'personal').owner_department_name = '工程研发部'
        db.add_all([
            EmployeeOrgMonth(month='2026-11', employee_key='sample-one', employee_name='林工程', department_name='工程研发部',
                             biz_group_name='工程平台组', details_ready=True, is_rd_system=True),
            EmployeeOrgMonth(month='2026-11', employee_key='sample-two', employee_name='林工程', department_name='交付部',
                             biz_group_name='工程平台组', details_ready=True),
            EmployeeOrgMonth(month='2026-12', employee_key='sample-three', employee_name='新工程', department_name='工程研发部',
                             biz_group_name='工程平台组', details_ready=True),
        ])
    statements = []
    def record(conn, cursor, sql, *args):
        statements.append(sql.lower())
    event.listen(bind, 'before_cursor_execute', record)
    try:
        with sessions() as db:
            items = page_metrics.dashboard_filter_options(db, '工程', '2026-11', 'rd_system', 23)
            assert page_metrics.dashboard_filter_options(db, '%工程', '2026-11') == []
    finally:
        event.remove(bind, 'before_cursor_execute', record)
    assert {item['kind'] for item in items} == {'workspace', 'owner', 'department', 'person', 'group'}
    assert [item['id'] for item in items if item['kind'] == 'workspace'] == ['good']
    assert {item['id'] for item in items if item['kind'] == 'person'} == {'sample-one', 'sample-two'}
    assert {item['department'] for item in items if item['kind'] == 'group'} == {'工程研发部', '交付部'}
    assert not any('from documents' in sql or 'from historical_file_nodes' in sql for sql in statements)


def test_increment_distribution_matches_filtered_trend(local):
    sessions, _ = local
    with sessions() as db:
        owner = metrics.increments_tree(db, year='2026', scope='rd_system', group_by='owner', owner_department='New')
        uploader = metrics.increments_tree(db, month='2026-10', group_by='uploader')
        filtered = metrics.increments_tree(db, month='2026-10', group_by='uploader', department='Old')
    assert [row['label'] for row in owner['breakdown']] == ['New']
    assert sum(row['total'] for row in owner['rows']) == sum(row['total'] for row in owner['breakdown']) == 2
    assert [(row['label'], row['total']) for row in uploader['breakdown']] == [('Old', 1)]
    assert [(row['label'], row['total']) for row in filtered['breakdown']] == [('Synthetic group', 1)]


def test_day_drill_keeps_month_context_and_narrows_rank_without_score_reads(local):
    sessions, bind = local
    statements = []
    def record(conn, cursor, sql, *args): statements.append(sql.lower())
    event.listen(bind, 'before_cursor_execute', record)
    try:
        with sessions() as db:
            data = metrics.increments_tree(db, month='2026-11', day='2026-11-01', scope='rd_system', group_by='owner',
                                           owner_department='New', exact_org=True, include_scores=False)
    finally:
        event.remove(bind, 'before_cursor_execute', record)
    assert [row['key'] for row in data['rows']] == ['2026-11-01', '2026-11-02']
    assert [(row['workspace_id'], row['total']) for row in data['breakdown']] == [('good', 1)]
    assert not any('from review_instances' in stmt or 'from documents' in stmt for stmt in statements)


def test_document_search_matches_cst_scope_with_baseline_creation_time(local, monkeypatch):
    from app import document_search
    sessions, bind = local
    monkeypatch.setattr(document_search, 'use_projected_statistics', lambda: True)
    settings = Settings(_env_file=None, metadata_only=True, content_extract_enabled=False)
    monkeypatch.setattr(document_search, 'get_settings', lambda: settings)
    with sessions.begin() as db:
        db.add_all([HistoricalFileNode(snapshot_id='synthetic-baseline', node_id='base', workspace_id='personal', node_type='file',
                                       creator_user_id='union-a', source_created_at='2026-11-01T05:00:00+08:00'),
                    Document(node_id='folder', workspace_id='good', name='专项资料', is_folder=True),
                    Document(node_id='nested', workspace_id='good', name='架构说明', parent_node_id='folder',
                             source_created_at='2026-11-01T03:00:00+08:00'),
                    Document(node_id='pending', workspace_id='good', name='架构纪要', directory_pending=True,
                             source_created_at='2026-11-01T09:00:00+08:00'),
                    Document(node_id='yesterday', workspace_id='good', name='昨日记录', source_created_at='2026-10-31T15:59:59Z')])
    parameters = dict(query='', kind='all', workspace_id='', folder='', year='', month='', day='', date_from='', date_to='',
                      scope='', owner='', uploader_department='', biz_group='', employee='', uploader='', cursor='', previous=False, limit=30)
    def search(db, **filters): return document_search.search(db, **(parameters | filters))
    statements = []
    def record(conn, cursor, sql, *args): statements.append(sql.lower())
    event.listen(bind, 'before_cursor_execute', record)
    try:
        with sessions() as db:
            scope = search(db, day='2026-11-01', scope='rd_system', owner='New', employee='employee-a', kind='file')
            inside = search(db, workspace_id='good', folder='folder')
            pending = search(db, query='架构纪要')
            all_items = search(db, workspace_id='good')['items']
            assert [row['workspace_id'] for row in search(db)['items'] if row['node_id'] == 'base'] == ['good']
            first = search(db, workspace_id='good', limit=2)
            second = search(db, workspace_id='good', limit=2, cursor=first['next_cursor'])
            back = search(db, workspace_id='good', limit=2, cursor=second['previous_cursor'], previous=True)
    finally:
        event.remove(bind, 'before_cursor_execute', record)
    assert [(row['node_id'], row['created_day']) for row in scope['items']] == [('base', '2026-11-01')]
    assert inside['items'][0]['path'] == [{'node_id': 'folder', 'name': '专项资料'}]
    assert pending['items'][0]['path'] is None
    assert any(row['kind'] == 'folder' for row in all_items)
    assert first['items'] + second['items'] == all_items[:4]
    assert first['items'] == back['items']
    assert not any('select count(' in stmt for stmt in statements)


def test_personal_only_and_old_month_are_prepared_without_expanding_bi_scope(local):
    sessions, _ = local
    with sessions.begin() as db:
        from app.bi_models import BIUploadDay
        db.add(BIUploadDay(workspace_id='personal', month='2020-01', day='2020-01-01', identity_kind='user_id', source_key='old-personal', file_count=1))
        db.add(BIDirtyScope(scope_key='page_month/2020-01'))
        # Clear newer page-cache work to select the older personal-only month.
        db.query(BIDirtyScope).filter(BIDirtyScope.scope_key.like('page_month/2026%')).delete(synchronize_session=False)
    calls=[]
    version={'month':'2020-01','directoryVersion':'old-v','policyVersion':'p','resolvedSnapshotMonth':'2020-01'}
    class Remote:
        async def master_status(self): return {'policyVersion':'p','monthlyDirectoryVersions':{'2020-01':'old-v'}}
        async def directory_version(self, month): return version
        async def employee(self, path, params):
            calls.append(params)
            return {**version,'total':1,'items':[{'employeeKey':'old-employee','name':'Synthetic','dept':'Historical department','biz':'Historical group','isRdSystem':True,'isActive':False}]}
        async def resolve(self, keys):
            return [{**version,'status':'matched','employeeKey':'old-employee','matched':True,'includeInOfficialStats':True} for _ in keys]
    assert asyncio.run(prepare_slice(sessions, Remote()))
    with sessions() as db:
        assert db.get(BIIdentityMonth, ('2020-01','user_id','old-personal')).include_official
        assert db.scalar(select(EmployeeOrgMonth).where(EmployeeOrgMonth.month=='2020-01')).department_name == 'Historical department'
        assert db.get(BIDirtyScope, 'page_month/2020-01') is None
    assert calls and calls[0]['includeInactive'] == 'true'


def test_bad_org_pagination_preserves_previous_month_and_blank_names_do_not_refetch(local):
    sessions, _ = local
    version={'directoryVersion':'new-v','policyVersion':'p','resolvedSnapshotMonth':'2026-11'}
    class Invalid:
        async def employee(self,*args,**kwargs):
            return {**version,'total':2,'items':[{'employeeKey':'duplicate'},{'employeeKey':'duplicate'}]}
    with pytest.raises(RuntimeError, match='duplicate'):
        asyncio.run(prepare_month(sessions,'2026-11',version,Invalid(),{}))
    with sessions() as db:
        assert db.scalar(select(EmployeeOrgMonth).where(EmployeeOrgMonth.month=='2026-11')).directory_version == 'v'
    with sessions.begin() as db:
        rows=db.scalars(select(EmployeeOrgMonth).where(EmployeeOrgMonth.month=='2026-11')).all()
        for r in rows: r.employee_name=''
    class Forbidden:
        async def employee(self,*args,**kwargs): pytest.fail('ready month must not be rewritten for a blank display name')
    asyncio.run(prepare_month(sessions,'2026-11',{'directoryVersion':'v','policyVersion':'p','resolvedSnapshotMonth':''},Forbidden(),{}))


def test_org_page_total_change_does_not_replace_old_snapshot(local):
    sessions,_=local
    version={'directoryVersion':'new-v','policyVersion':'p','resolvedSnapshotMonth':'2026-11'}
    class Changing:
        async def employee(self,path,params):
            offset=params['offset']
            return {**version,'total':3 if not offset else 2,'offset':offset,
                    'items':[{'employeeKey':str(offset),'name':'Synthetic'}]}
    with pytest.raises(RuntimeError,match='inconsistent'):
        asyncio.run(prepare_month(sessions,'2026-11',version,Changing(),{}))
    with sessions() as db:
        assert db.scalar(select(EmployeeOrgMonth).where(EmployeeOrgMonth.month=='2026-11')).directory_version=='v'


def test_identity_preparation_has_one_shared_nonblocking_writer(local):
    from app.bi_push import identity_lock
    sessions,_=local
    with identity_lock(sessions):
        with pytest.raises(RuntimeError,match='identity_prepare_busy'):
            with identity_lock(sessions): pytest.fail('second writer entered')
    with identity_lock(sessions): pass


def test_failed_month_is_delayed_and_other_month_can_progress(local,monkeypatch):
    from app import bi_push
    from app.db import utcnow
    sessions,_=local
    with sessions.begin() as db:
        db.query(BIDirtyScope).delete(synchronize_session=False)
        db.add_all([BIDirtyScope(scope_key='page_month/2026-11',requested_at=utcnow()),
                    BIDirtyScope(scope_key='page_month/2026-10',requested_at=utcnow())])
    calls=[]
    async def prepare(sessions,inputs,remote):
        month=next(iter(inputs));calls.append(month)
        if month=='2026-11': raise RuntimeError('synthetic bad month')
    monkeypatch.setattr(bi_push,'prepare_identities',prepare)
    with pytest.raises(RuntimeError):asyncio.run(prepare_slice(sessions,object()))
    assert asyncio.run(prepare_slice(sessions,object()))
    assert calls==['2026-11','2026-10']


def test_page_scan_migration_is_idempotent_and_only_queues_aggregate_months(local):
    import importlib.util
    from pathlib import Path
    from sqlalchemy import inspect, text
    sessions,bind=local
    script=Path(__file__).resolve().parents[1]/'scripts/migrate_page_scan.py'
    spec=importlib.util.spec_from_file_location('synthetic_page_migration',script)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    with bind.begin() as conn:
        conn.execute(text('ALTER TABLE employee_org_month_cache DROP COLUMN employee_name'))
        conn.execute(text('ALTER TABLE employee_org_month_cache DROP COLUMN details_ready'))
    assert module.migrate(bind)['ok']
    with sessions() as db:
        generations={r.scope_key:r.generation for r in db.scalars(select(BIDirtyScope))}
    assert module.migrate(bind)['ok']
    with sessions() as db:
        assert {r.scope_key:r.generation for r in db.scalars(select(BIDirtyScope))}==generations
    columns={r['name'] for r in inspect(bind).get_columns('employee_org_month_cache')}
    assert {'employee_name','details_ready'}<=columns


def test_dashboard_accepts_mysql_decimal_sum_counts(local,monkeypatch):
    from decimal import Decimal
    from types import SimpleNamespace
    from app import main
    sessions,_=local
    with sessions() as db:
        original=db.execute
        def execute(statement,*args,**kwargs):
            if 'kg_bi_quality_month' in str(statement):
                return SimpleNamespace(all=lambda:[('2026-11',Decimal('123'),Decimal('2')),('2026-10',Decimal('75'),Decimal('1'))])
            return original(statement,*args,**kwargs)
        monkeypatch.setattr(db,'execute',execute)
        result=main.dashboard(db)
        assert result['metrics']['average_ai_score']==66.0
