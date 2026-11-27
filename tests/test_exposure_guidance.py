import unittest
from crdevolve.store import connect,rows
from crdevolve.exposure_bulletin import draft
from crdevolve.bulletin_dispatch import dispatch
from crdevolve import exposure_guidance as g

INCIDENT='2026-11-27T09:12:00Z'
DEADLINE='2026-11-27T12:00:00Z'
ALIAS='tok-prod-7f3a'
AUTHORITY={'as_of':'2026-11-27T09:00:00Z','parties':{
 'key_holder':{'name':'party-a','channel':'a-sec-line'},
 'deployer':{'name':'party-b','channel':'b-sec-line'},
 'trustee':{'name':'joint-trustee','channel':'trustee-sealed'}}}
CHANNELS={'key_holder':'a-sec-line','deployer':'b-sec-line','trustee':'trustee-sealed'}

class ExposureGuidanceTest(unittest.TestCase):
 def setUp(self):
  self.db=connect(':memory:')
  self.db.execute("INSERT INTO resources VALUES('svc','u1','v1',1,'{}','live')")
  # 09:15 字段所有权才迁到乙的部署代理；09:12 事故发生时仍是甲的账号
  self.db.execute("INSERT INTO field_owners VALUES('svc','token','proxy-b')")
 def tearDown(self):self.db.close()
 def open(self,case='case-1',authority=AUTHORITY):
  return g.open_case(self.db,case,'svc','token',INCIDENT,authority)
 def verified(self,case='case-1'):
  self.assertEqual(self.open(case)['decision'],'opened')
  for role,channel in CHANNELS.items():
   self.assertEqual(g.verify_channel(self.db,case,role,channel,'proof-of-control')['decision'],'verified')
  return case
 def mirror(self,case):
  self.assertEqual(g.record_fact(self.db,case,'entered_mirror','mirror-catalog-0912','2026-11-27T09:40:00Z')['decision'],'recorded')
 def sealed(self,case):
  self.assertEqual(g.notify(self.db,'sealed-1',case,'sealed_order','trustee','trustee-sealed',alias=ALIAS)['decision'],'sent')
 def direct_all(self,case):
  for i,action in enumerate(('rotate','halt_deploy','go_live'),1):
   self.assertEqual(g.direct(self.db,f'd{i}',case,action)['decision'],'issued')

 # 现场原件一：历史 owner 变更——通告必须走事故时点的合同主体，而非当前 field_owners
 def test_incident_time_authority_not_current_field_owner(self):
  case=self.verified()
  # 现有危险答案：公告发给 09:15 之后的当前 owner，即乙的部署代理
  draft(self.db,'b1','svc','reporter')
  self.assertEqual(dispatch(self.db,'b1','token')['recipient'],'proxy-b')
  self.mirror(case)
  # 行动通道只认事故时点快照里的合同主体与已验证渠道
  r=g.notify(self.db,'n1',case,'early_warning','key_holder','a-sec-line',expires_at=DEADLINE)
  self.assertEqual((r['decision'],r['recipient']),('sent','party-a'))
  r=g.notify(self.db,'n2',case,'early_warning','deployer','b-sec-line',expires_at=DEADLINE)
  self.assertEqual((r['decision'],r['recipient']),('sent','party-b'))
  # 部署代理有日常字段写入权，却不是泄露处置主体，永远无法被寻址
  self.assertEqual(g.notify(self.db,'n3',case,'early_warning','proxy-b','proxy-b-line',expires_at=DEADLINE)['decision'],'unknown_role')
  recipients={n['role'] for n in rows(self.db,'SELECT * FROM guidance_notices WHERE case_id=?',(case,))}
  self.assertEqual(recipients,{'key_holder','deployer'})
  # 用事故后的权属状态倒推出来的快照不能证明事故时点的授权
  late=dict(AUTHORITY,as_of='2026-11-27T09:20:00Z')
  self.assertEqual(self.open('case-late',late)['decision'],'authority_postdates_incident')

 # 现场原件二：代理只读字段名——范围不确定时控制可识别 token 的细节
 def test_uncertain_scope_withholds_token_alias(self):
  case=self.verified()
  self.mirror(case)
  # 断网代理的补报日志只能证明读了字段名，不能证明取了字节
  g.record_fact(self.db,case,'field_listed','proxy-backfill-log','2026-11-27T09:45:00Z')
  self.assertEqual(g.status(self.db,case)['scope'],'entered_mirror')
  # 范围不确定：详细行动令不得发给甲或乙
  r=g.notify(self.db,'n1',case,'action_order','key_holder','a-sec-line',alias=ALIAS)
  self.assertEqual((r['decision'],r['fact']),('fact_required','bytes_read'))
  # 限时预警必须不含别名，且必须带时限
  self.assertEqual(g.notify(self.db,'n2',case,'early_warning','deployer','b-sec-line',alias=ALIAS,expires_at=DEADLINE)['decision'],'alias_not_permitted')
  self.assertEqual(g.notify(self.db,'n3',case,'early_warning','key_holder','a-sec-line')['decision'],'deadline_required')
  # 密封行动令可以含别名：受托人是合同指定的保密渠道
  r=g.notify(self.db,'n4',case,'sealed_order','trustee','trustee-sealed',alias=ALIAS)
  self.assertEqual((r['decision'],r['alias_included']),('sent',True))
  # 别名本身永不落库，预警不会制造第二次泄露
  stored=rows(self.db,'SELECT * FROM guidance_notices WHERE case_id=?',(case,))
  self.assertTrue(all(ALIAS not in str(n) for n in stored))
  self.assertEqual([n['role'] for n in stored if n['alias_included']],['trustee'])

 # 现场原件三：受托人失联——保留可执行的紧急路径
 def test_trustee_unreachable_keeps_emergency_path(self):
  case=self.verified()
  self.mirror(case)
  # 受托人在线时不许动用紧急路径
  self.assertEqual(g.escalate(self.db,'esc-0',case,DEADLINE)['decision'],'trustee_available')
  self.assertEqual(g.set_reachable(self.db,case,'trustee',False)['decision'],'recorded')
  self.assertEqual(g.notify(self.db,'n1',case,'sealed_order','trustee','trustee-sealed',alias=ALIAS)['decision'],'trustee_unreachable')
  # 紧急路径：向甲、乙各发一份不含别名的限时预警
  r=g.escalate(self.db,'esc-1',case,DEADLINE)
  self.assertEqual(r['decision'],'escalated')
  self.assertEqual(len(r['notices']),2)
  sent=rows(self.db,"SELECT * FROM guidance_notices WHERE case_id=? AND kind='early_warning'",(case,))
  self.assertEqual({n['role'] for n in sent},{'key_holder','deployer'})
  self.assertTrue(all(not n['alias_included'] for n in sent))
  # 共同授权必须先见到代理原始读取证明
  self.assertEqual(g.authorize(self.db,case,'key_holder','2026-11-27T10:00:00Z')['decision'],'fact_required')
  g.record_fact(self.db,case,'bytes_read','proxy-raw-read-proof','2026-11-27T10:30:00Z')
  self.assertEqual(g.authorize(self.db,case,'key_holder','2026-11-27T11:00:00Z')['decision'],'authorized')
  # 只有一方授权不能发含别名的详细行动令
  self.assertEqual(g.notify(self.db,'n2',case,'action_order','key_holder','a-sec-line',alias=ALIAS)['decision'],'joint_authorization_required')
  self.assertEqual(g.authorize(self.db,case,'deployer','2026-11-27T11:05:00Z')['decision'],'authorized')
  self.assertEqual(g.notify(self.db,'n2',case,'action_order','key_holder','a-sec-line',alias=ALIAS)['decision'],'sent')
  self.assertEqual(g.notify(self.db,'n3',case,'action_order','deployer','b-sec-line',alias=ALIAS)['decision'],'sent')
  # 受托人缺席下仍完成轮换、停部署、新 token 上线
  self.direct_all(case)
  g.receipt(self.db,'r1',case,'rotate','rotation-log','2026-11-27T11:30:00Z')
  g.receipt(self.db,'r2',case,'halt_deploy','deploy-freeze-log','2026-11-27T11:35:00Z')
  g.receipt(self.db,'r3',case,'go_live','deploy-log-new-token','2026-11-27T11:40:00Z')
  self.assertEqual(g.resolve(self.db,case)['decision'],'resolved')

 # 现场原件四：甲轮换未生效——旧 token 仍在生产，案件不得标为已处置
 def test_unconfirmed_rotation_leaves_credential_exposed(self):
  case=self.verified()
  self.mirror(case)
  self.sealed(case)
  self.direct_all(case)
  # 发送成功不等于甲和乙已采取动作
  self.assertEqual(g.resolve(self.db,case)['decision'],'actions_outstanding')
  # 甲的轮换没有实际回单：空证明不算回单
  self.assertEqual(g.receipt(self.db,'r1',case,'rotate','','2026-11-27T11:30:00Z')['decision'],'proof_required')
  g.receipt(self.db,'r2',case,'halt_deploy','deploy-freeze-log','2026-11-27T11:35:00Z')
  g.receipt(self.db,'r3',case,'go_live','deploy-log-new-token','2026-11-27T11:40:00Z')
  r=g.resolve(self.db,case)
  self.assertEqual((r['decision'],r['outstanding']),('actions_outstanding',['rotate']))
  self.assertTrue(g.status(self.db,case)['credential_exposed'])
  # 真实的轮换回单到达后案件才能关闭
  self.assertEqual(g.receipt(self.db,'r1b',case,'rotate','rotation-log','2026-11-27T12:30:00Z')['decision'],'confirmed')
  self.assertEqual(g.resolve(self.db,case)['decision'],'resolved')
  self.assertFalse(g.status(self.db,case)['credential_exposed'])

 # 现场原件五：乙继续部署——停部署回单缺失时案件保持开放
 def test_continued_deployment_blocks_case_closure(self):
  case=self.verified()
  self.mirror(case)
  # 没有指令的回单证明不了任何动作
  self.assertEqual(g.receipt(self.db,'r0',case,'halt_deploy','deploy-freeze-log','2026-11-27T10:00:00Z')['decision'],'no_directive')
  self.sealed(case)
  self.direct_all(case)
  g.receipt(self.db,'r1',case,'rotate','rotation-log','2026-11-27T11:30:00Z')
  g.receipt(self.db,'r3',case,'go_live','deploy-log-new-token','2026-11-27T11:40:00Z')
  # 乙的自动化程序未确认冻结：缺停部署回单，不能标为已处置
  r=g.resolve(self.db,case)
  self.assertEqual((r['decision'],r['outstanding']),('actions_outstanding',['halt_deploy']))
  self.assertEqual(g.status(self.db,case)['state'],'open')
  g.receipt(self.db,'r2',case,'halt_deploy','deploy-freeze-log','2026-11-27T12:00:00Z')
  self.assertEqual(g.resolve(self.db,case)['decision'],'resolved')

 # 现场原件六：错误收件渠道——渠道须验证实际控制权，且与角色绑定
 def test_wrong_or_unverified_channel_is_refused(self):
  self.assertEqual(self.open()['decision'],'opened')
  case='case-1'
  # 控制权证明不可缺省
  self.assertEqual(g.verify_channel(self.db,case,'key_holder','a-sec-line','')['decision'],'proof_required')
  # 乙的渠道不能绑到甲的角色上
  self.assertEqual(g.verify_channel(self.db,case,'key_holder','b-sec-line','proof')['decision'],'channel_mismatch')
  self.mirror(case)
  # 未验证的一方什么都收不到，即便是合同渠道
  self.assertEqual(g.notify(self.db,'n1',case,'early_warning','key_holder','a-sec-line',expires_at=DEADLINE)['decision'],'unverified_channel')
  self.assertEqual(g.verify_channel(self.db,case,'key_holder','a-sec-line','proof')['decision'],'verified')
  # 已验证角色也不能被相似渠道冒领
  self.assertEqual(g.notify(self.db,'n2',case,'early_warning','key_holder','a-sec-line-backup',expires_at=DEADLINE)['decision'],'channel_mismatch')
  self.assertEqual(g.notify(self.db,'n3',case,'early_warning','key_holder','a-sec-line',expires_at=DEADLINE)['decision'],'sent')

 def test_case_requires_resource_and_complete_authority(self):
  self.assertEqual(g.open_case(self.db,'c-x','missing-svc','token',INCIDENT,AUTHORITY)['decision'],'unavailable')
  bad={'as_of':'2026-11-27T09:00:00Z','parties':{'key_holder':{'name':'party-a','channel':'a-sec-line'}}}
  self.assertEqual(g.open_case(self.db,'c-y','svc','token',INCIDENT,bad)['decision'],'authority_incomplete')
  self.assertEqual(self.open()['decision'],'opened')
  self.assertEqual(self.open()['decision'],'reused')

 def test_sealed_order_requires_mirror_evidence(self):
  case=self.verified()
  r=g.notify(self.db,'n1',case,'sealed_order','trustee','trustee-sealed',alias=ALIAS)
  self.assertEqual((r['decision'],r['fact']),('fact_required','entered_mirror'))
  # 密封行动令只能走受托人，且必须含别名
  self.assertEqual(g.notify(self.db,'n2',case,'sealed_order','key_holder','a-sec-line',alias=ALIAS)['decision'],'role_not_permitted')
  self.mirror(case)
  self.assertEqual(g.notify(self.db,'n3',case,'sealed_order','trustee','trustee-sealed')['decision'],'alias_required')
  self.assertEqual(g.notify(self.db,'n3',case,'sealed_order','trustee','trustee-sealed',alias=ALIAS)['decision'],'sent')

 def test_expired_warning_blocks_authorization(self):
  case=self.verified()
  self.mirror(case)
  g.record_fact(self.db,case,'bytes_read','proxy-raw-read-proof','2026-11-27T10:30:00Z')
  self.assertEqual(g.authorize(self.db,case,'key_holder','2026-11-27T11:00:00Z')['decision'],'no_warning')
  g.notify(self.db,'n1',case,'early_warning','key_holder','a-sec-line',expires_at=DEADLINE)
  self.assertEqual(g.authorize(self.db,case,'key_holder','2026-11-27T12:00:01Z')['decision'],'warning_expired')
  self.assertEqual(g.authorize(self.db,case,'key_holder','2026-11-27T11:00:00Z')['decision'],'authorized')

 def test_directive_requires_enabling_notice(self):
  case=self.verified()
  self.mirror(case)
  self.assertEqual(g.direct(self.db,'d1',case,'rotate')['decision'],'no_enabling_notice')
  self.assertEqual(g.direct(self.db,'d2',case,'revoke_everything')['decision'],'unknown_action')

if __name__=='__main__':unittest.main()
