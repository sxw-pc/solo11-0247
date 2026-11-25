import json,tempfile,unittest
from pathlib import Path
import crdevolve
from crdevolve.store import connect,execute,replay,one
ROOT=Path(__file__).resolve().parents[1]
assert Path(crdevolve.__file__).resolve().is_relative_to(ROOT)
print('module_file',crdevolve.__file__)

class Workflows(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.path=Path(self.tmp.name)/'state.sqlite';self.db=connect(str(self.path));self.n=0
 def tearDown(self):self.db.close();self.tmp.cleanup()
 def act(self,sub,op,**fields):
  self.n+=1;return execute(self.db,sub,dict(request_id=f'custom-{self.n}',op=op,**fields))['decision']
 def fixture(self,name):
  sub=name.split('_')[0]
  return [execute(self.db,x.get('subsystem',sub),x) for x in json.loads((ROOT/'fixtures'/f'{name}.json').read_text(encoding='utf-8'))]
 def base(self):self.fixture('schema_normal');self.fixture('migration_normal')
 def test_all_fixtures_and_row_replay(self):
  outcomes=[]
  for kind in ('normal','failure'):
   for sub in ('schema','migration','reconcile'):outcomes.extend(self.fixture(f'{sub}_{kind}'))
  self.assertIn('lossy_edge',[x['decision'] for x in outcomes])
  self.assertIn('deleted',[x['decision'] for x in outcomes])
  self.assertTrue(replay(str(self.path))['verified'])
 def test_schema_roundtrip_rejects_ambiguous_rename(self):
  self.fixture('schema_normal')
  self.act('schema','register',version='v2',required=['desired'],defaults={},revision=1)
  self.assertEqual(self.act('schema','edge',id='bad',source='v1',target='v2',rename={'replicas':'desired','shadow':'desired'}),'ambiguous_conversion')
 def test_storage_version_requires_conversion_path(self):
  self.fixture('schema_normal')
  self.act('migration','submit',name='x',uid='u',version='v1',rv=1,spec={'replicas':2})
  self.act('schema','register',version='v2',required=['desired'],defaults={},revision=1)
  self.assertEqual(self.act('schema','activate',version='v2'),'unconvertible_resource')
 def test_stale_resource_and_uid_conflict(self):
  self.fixture('schema_normal')
  self.assertEqual(self.act('migration','submit',name='x',uid='u',version='v1',rv=1,spec={'replicas':2}),'stored')
  self.assertEqual(self.act('migration','submit',name='x',uid='other',version='v1',rv=2,spec={'replicas':2}),'identity_or_version_conflict')
  self.assertEqual(self.act('migration','submit',name='x',uid='u',version='v1',rv=1,spec={'replicas':3}),'identity_or_version_conflict')
 def test_checkpoint_is_bound_to_resource_version(self):
  self.fixture('schema_normal')
  self.act('migration','submit',name='x',uid='u',version='v1',rv=1,spec={'replicas':2})
  self.act('schema','register',version='v2',required=['desired'],defaults={},revision=1)
  self.act('schema','edge',id='e',source='v1',target='v2',rename={'replicas':'desired'})
  self.act('schema','activate',version='v2')
  self.act('migration','plan',id='batch',target='v2')
  self.assertEqual(self.act('migration','plan',id='another',target='v2'),'concurrent_batch')
  self.act('migration','submit',name='x',uid='u',version='v1',rv=2,spec={'replicas':3})
  self.assertEqual(self.act('migration','convert',batch='batch',name='x'),'resource_changed')
  self.assertEqual(self.act('migration','resume',batch='batch',name='x'),'resume_denied')
  self.assertEqual(self.act('migration','cancel',batch='batch'),'cancelled')
  self.assertEqual(self.act('migration','plan',id='new-batch',target='v2'),'planned')
  self.assertEqual(self.act('migration','convert',batch='new-batch',name='x'),'converted')
 def test_field_owner_conflict_uses_edge_rename(self):
  self.fixture('schema_normal')
  self.act('migration','submit',name='x',uid='u',version='v1',rv=1,spec={'replicas':2})
  self.act('migration','owner',name='x',uid='u',field='replicas',owner='user')
  self.act('migration','owner',name='x',uid='u',field='desired',owner='controller')
  self.act('schema','register',version='v2',required=['desired'],defaults={},revision=1)
  self.act('schema','edge',id='e',source='v1',target='v2',rename={'replicas':'desired'})
  self.act('schema','activate',version='v2')
  self.act('migration','plan',id='batch',target='v2')
  self.assertEqual(self.act('migration','convert',batch='batch',name='x',renames={}), 'field_owner_conflict')
 def test_reconcile_rejects_unmigrated_resource(self):
  self.fixture('schema_normal');self.act('migration','submit',name='x',uid='u',version='v1',rv=1,spec={'replicas':2})
  self.act('schema','register',version='v2',required=['desired'],defaults={},revision=1);self.act('schema','edge',id='e',source='v1',target='v2',rename={'replicas':'desired'});self.act('schema','activate',version='v2')
  self.assertEqual(self.act('reconcile','plan',id='e1',name='x',kind='quota'),'unmigrated_resource')
 def test_effect_and_receipt_bind_uid_and_revision(self):
  self.base();self.act('reconcile','plan',id='e1',name='service-a',kind='quota')
  self.assertEqual(self.act('reconcile','ack',id='bad',effect='e1',uid='uid-a',revision=2,status='ok'),'stale_receipt')
  self.assertEqual(self.act('reconcile','apply',effect='e1'),'submitted')
  self.assertEqual(self.act('reconcile','ack',id='bad2',effect='e1',uid='other',revision=2,status='ok'),'stale_receipt')
  self.assertEqual(self.act('reconcile','ack',id='good',effect='e1',uid='uid-a',revision=2,status='ok'),'confirmed')
 def test_delete_waits_for_release_receipt(self):
  self.base();self.act('reconcile','plan',id='e1',name='service-a',kind='quota');self.act('reconcile','apply',effect='e1');self.act('reconcile','ack',id='ok',effect='e1',uid='uid-a',revision=2,status='ok')
  self.assertEqual(self.act('reconcile','delete',name='service-a',uid='uid-a'),'waiting_release')
  self.assertEqual(self.act('reconcile','release',name='service-a',uid='uid-a'),'release_receipt_missing')
  self.assertEqual(self.act('reconcile','finalize',name='service-a',uid='uid-a'),'finalizer_blocked')
  self.assertEqual(self.act('reconcile','release_ack',id='release-ok',effect='e1',uid='uid-a',revision=2),'release_confirmed')
  self.assertEqual(self.act('reconcile','release',name='service-a',uid='uid-a'),'released')
  self.assertEqual(self.act('reconcile','finalize',name='service-a',uid='uid-a'),'deleted')
 def test_request_id_conflict(self):
  x={'request_id':'same','op':'register','version':'v1','required':['replicas'],'defaults':{},'revision':1}
  self.assertEqual(execute(self.db,'schema',x)['decision'],'registered')
  self.assertEqual(execute(self.db,'schema',dict(x,version='v2'))['decision'],'request_conflict')
 def test_field_owner_moves_with_converted_field(self):
  self.base()
  self.assertIsNone(one(self.db,'SELECT * FROM field_owners WHERE name=? AND field=?',('service-a','replicas')))
  self.assertEqual(one(self.db,'SELECT owner FROM field_owners WHERE name=? AND field=?',('service-a','desired'))['owner'],'team-a')
 def test_old_schema_effect_cannot_apply_or_ack_after_activation(self):
  self.base()
  self.assertEqual(self.act('reconcile','plan',id='old-plan',name='service-a',kind='quota'),'planned')
  self.assertEqual(self.act('reconcile','plan',id='sent-plan',name='service-a',kind='quota'),'planned')
  self.assertEqual(self.act('reconcile','apply',effect='sent-plan'),'submitted')
  self.act('schema','register',version='v3',required=['target'],defaults={},revision=1)
  self.act('schema','edge',id='v2-v3',source='v2',target='v3',rename={'desired':'target'})
  self.assertEqual(self.act('schema','activate',version='v3'),'active')
  self.assertEqual(self.act('reconcile','apply',effect='old-plan'),'stale_effect')
  self.assertEqual(self.act('reconcile','ack',id='late',effect='sent-plan',uid='uid-a',revision=2,status='ok'),'stale_receipt')
 def test_target_schema_switch_stops_frozen_batch(self):
  self.fixture('schema_normal');self.act('migration','submit',name='x',uid='u',version='v1',rv=1,spec={'replicas':2})
  self.act('schema','register',version='v2',required=['desired'],defaults={},revision=1)
  self.act('schema','edge',id='e12',source='v1',target='v2',rename={'replicas':'desired'})
  self.act('schema','activate',version='v2');self.act('migration','plan',id='old-batch',target='v2')
  self.act('schema','register',version='v3',required=['replicas'],defaults={},revision=1)
  self.act('schema','edge',id='e13',source='v1',target='v3',rename={})
  self.assertEqual(self.act('schema','activate',version='v3'),'active')
  self.assertEqual(self.act('migration','convert',batch='old-batch',name='x'),'target_schema_changed')
 def test_effect_ack_fails_after_same_uid_new_resource_version(self):
  self.base();self.act('reconcile','plan',id='effect',name='service-a',kind='quota')
  self.act('reconcile','apply',effect='effect')
  self.act('migration','submit',name='service-a',uid='uid-a',version='v2',rv=3,spec={'desired':4})
  self.assertEqual(self.act('reconcile','ack',id='late',effect='effect',uid='uid-a',revision=2,status='ok'),'stale_receipt')
 def test_submit_cannot_resurrect_deleting_resource(self):
  self.base()
  self.assertEqual(self.act('reconcile','delete',name='service-a',uid='uid-a'),'waiting_release')
  self.assertEqual(self.act('migration','submit',name='service-a',uid='uid-a',version='v2',rv=3,spec={'desired':4}),'finalizer_in_progress')
  self.assertEqual(one(self.db,'SELECT status FROM resources WHERE name=?',('service-a',))['status'],'deleting')

if __name__=='__main__':unittest.main()
