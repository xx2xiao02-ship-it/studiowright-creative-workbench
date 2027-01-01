const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'packaging', 'ubuntu', 'snapshot', 'workbench', 'app.js'), 'utf8');
function load(name, context) {
  context.viewedFlowScreenshots ??= new Set();
  const match = source.match(new RegExp('^(?:async )?function ' + name + '\\([^]*?^}', 'm'));
  assert.ok(match, name + ' should exist');
  vm.runInContext(match[0], context);
}

test('Gemini account heading shows its verified membership separately from availability', () => {
  const context = vm.createContext({});
  for (const name of ['esc', 'geminiAccountHeading']) load(name, context);
  const heading = context.geminiAccountHeading;
  assert.equal(heading({gemini:'verified',gemini_subscription_tier:'Google AI Pro'}),
    '<span>Gemini <small>· Google AI Pro</small></span>');
  assert.equal(heading({gemini:'verified'}), '<span>Gemini</span>');
  assert.equal(heading({gemini:'unlinked',gemini_subscription_tier:'Google AI Pro'}), '<span>Gemini</span>');
  assert.equal(heading({gemini:'verified',gemini_removed:true,gemini_subscription_tier:'Google AI Pro'}), '<span>Gemini</span>');
});

test('Gemini Pro and Ultra membership has a badge independently of verified model colors', () => {
  const context = vm.createContext({});
  for (const name of ['esc','accountAvatarMarkup']) load(name,context);
  const render = context.accountAvatarMarkup;
  const pro = render('gol2xiao',null,'Google AI Pro');
  assert.match(pro, /aria-label="Google AI Pro"/);
  assert.match(pro, /class="account-avatar-membership"[^>]*>Pro<\/span>/);
  assert.doesNotMatch(pro, /has-gemini-/);
  const ultra = render('account',[{family:'gemini-4-carbon'}],'Google AI Ultra');
  assert.match(ultra, /aria-label="Google AI Ultra · 可用模型：Gemini 4 Carbon"/);
  assert.match(ultra, /class="account-avatar-membership"[^>]*>Ultra<\/span>/);
  assert.doesNotMatch(render('account',null,'Antigravity Starter Quota'), /account-avatar-membership/);
});

test('Gemini history names stored models and thinking tiers without guessing missing models', () => {
  const context = vm.createContext({chatEffortLabels:{low:'低',medium:'中',high:'高',xhigh:'超高'}});
  load('geminiRecordModelLabel', context);
  const label = model => context.geminiRecordModelLabel(model);
  assert.equal(label('gemini-3.8-flash-medium'), 'Gemini 3.8 Flash · 中档');
  assert.equal(label('gemini-4-hydrogen-low'), 'Gemini 4 Hydrogen · 低档');
  assert.equal(label('gemini-helium-xhigh'), 'Gemini Helium · 超高档');
  assert.equal(label('gemini-helium'), 'Gemini Helium');
  assert.equal(label('gemini-4-neon-xhigh'), 'Gemini 4 Neon · 超高档');
  assert.equal(label('gemini-4-carbon-high'), 'Gemini 4 Carbon · 高档');
  assert.equal(label('gemini-4-carbon'), 'Gemini 4 Carbon');
  assert.equal(label('historical-model'), 'historical-model');
  assert.equal(label(null), '—');
});

test('Gemini attempt history shows the actual switch and preserves missing account evidence', () => {
  const context = vm.createContext({state:{snapshot:{real_accounts:{items:[
    {key:'flow-account-a',email:'a@example.com'}, {key:'flow-account-b',email:'b@example.com'}
  ]}}}});
  for (const name of ['esc', 'renderGeminiAttempts']) load(name, context);
  const html = context.renderGeminiAttempts([
    {ordinal:1,account_key:'a',status:'failed',reason:'quota_or_rate_limit',submitted:1},
    {ordinal:2,account_key:'b',status:'failed',reason:'verification_required',submitted:0},
    {ordinal:3,account_key:'b',status:'completed'},
    {ordinal:4,status:'failed'}
  ]);
  assert.match(html, /首次尝试 · a@example\.com · 失败 · 上游返回额度或频率限制/);
  assert.match(html, /第 2 次尝试 · b@example\.com · 已换号 · 失败 · 需要 Google 额外核验 · 未发送/);
  assert.match(html, /第 3 次尝试 · b@example\.com · 成功/);
  assert.match(html, /第 4 次尝试 · 账号未记录/);
  context.state.snapshot = null;
  const early = context.renderGeminiAttempts([{ordinal:1,account_key:'a',account_label:'a@example.com',status:'completed'}]);
  assert.match(early, /首次尝试 · a@example\.com · 成功/);
});

test('automatic Gemini chats only offer models with an eligible account', () => {
  const flash = {id:'gemini-3.8-flash-medium', family:'gemini-3.8-flash', effort:'medium'};
  const hydrogen = {id:'gemini-4-hydrogen-medium', family:'gemini-4-hydrogen', effort:'medium'};
  const neon = {id:'gemini-4-neon-high', family:'gemini-4-neon', effort:'high'};
  const helium = {id:'gemini-helium-high', family:'gemini-helium', effort:'high'};
  const opus = {id:'claude-opus-5-5-medium', family:'claude-opus-5-5', effort:'medium',quota_group:'partner'};
  const accounts = [
    {key:'flow-account-ready', auto:true, gemini_model_options:[flash, hydrogen, helium]},
    {key:'flow-account-duplicate', auto:true, gemini_model_options:[hydrogen]},
    {key:'flow-account-paused', auto:false, gemini_model_options:[neon]},
    {key:'flow-account-limited', auto:false, partner:true, restriction:'quota_exhausted', gemini_model_options:[neon,helium,opus]},
    {key:'flow-account-unverified', auto:false, partner:false, gemini_model_options:[
      {...opus,id:'claude-opus-5-5-high',effort:'high'}
    ]}
  ];
  const context = vm.createContext({accounts, flashModel:flash.family,
    geminiAccountAvailability: (item,partner) => ({auto:partner?item.partner:item.auto,manual:partner?item.partner:item.auto}),
    officialAccount: item => ({data:{advanced_quota_restriction:item.restriction}})});
  load('geminiChatModelChoices', context);
  const options = key => JSON.stringify(vm.runInContext(`geminiChatModelChoices('${key}', accounts).map(option => option.id)`, context));
  assert.equal(options('auto'), JSON.stringify([hydrogen.id,helium.id,opus.id]));
  assert.equal(options('ready'), JSON.stringify([hydrogen.id,helium.id]));
  assert.equal(options('limited'), JSON.stringify([opus.id]));
});

test('a Gemini cooldown applies to the card, readiness and exact model without hiding partner models', () => {
  const now = Date.now()/1000;
  const gemini = 'gemini-4-hydrogen-medium';
  const partner = 'claude-opus-5-5-medium';
  const item = {key:'flow-account-a', gemini_channel:'official_antigravity_cli',
    gemini_model_options:[{id:gemini},{id:partner,quota_group:'partner'}]};
  const current = {account_key:'a', dispatch_eligible:true, partner_dispatch_eligible:true};
  const snapshot = {real_accounts:{available:true,items:[item]}};
  const channel = {available:true,production_send_available:true,accounts:[current],
    dispatch:{account_dispatch:{available:true,maximum:1,active:0}}};
  const quota = {status:'ok',checked_at:now-100,five_hour:{remaining_percent:0,reset_at:now+60},
    weekly:{remaining_percent:72}};
  const context = vm.createContext({state:{snapshot,channelStatus:channel},channelReadFailed:false,geminiProbeReasons:{},
    officialQuotaReadFailed:false, officialQuotaData:{accounts:{a:quota}}, officialAccount:()=>({data:current})});
  for (const name of ['geminiQuotaCooldown','geminiCardStatus','geminiAccountAvailability',
    'geminiSelectionReady','auditDispatchState','auditGeminiAccounts']) load(name,context);
  const audit = () => context.auditGeminiAccounts(snapshot,channel,context.officialQuotaData)[0];
  const card = () => context.geminiCardStatus(true,false,context.officialQuotaData?.accounts.a,now,false,null,current.advanced_quota_restriction);
  assert.equal(card().label,'额度冷却中');
  assert.equal(audit().status,'blocked');
  assert.equal(audit().issues[0].key,'quota_cooling');
  for (const key of ['a','auto']) {
    assert.equal(context.geminiSelectionReady(key,gemini),false);
    assert.equal(context.geminiSelectionReady(key,partner),true);
  }
  quota.five_hour.reset_at = now - 5;
  assert.equal(audit().status,'ready');
  assert.equal(context.geminiSelectionReady('auto',gemini),true);
  assert.equal(context.geminiSelectionReady('auto','gemini-4-neon-high'),false);
  current.advanced_quota_restriction = 'quota_exhausted';
  context.officialQuotaData = null;
  assert.equal(card().label,'额度冷却中');
  assert.equal(audit().status,'blocked');
  assert.equal(context.geminiSelectionReady('auto',gemini),false);
  assert.equal(context.geminiSelectionReady('auto',partner),true);
});

test('overview distribution applies segment widths through the browser style API', () => {
  let segments = [];
  const target = {
    innerHTML:'',
    querySelectorAll(selector) {
      assert.equal(selector, '[data-chart-width]');
      segments = [...this.innerHTML.matchAll(/data-chart-width="([^"]+)"/g)].map(([, width]) => ({
        dataset:{chartWidth:width}, style:{}
      }));
      return segments;
    }
  };
  const parts = [
    {label:'已完成', color:'chart-green', value:3},
    {label:'失败', color:'chart-rust', value:1},
    {label:'其他状态', color:'chart-slate', value:0}
  ];
  const context = vm.createContext({target, parts});
  for (const name of ['esc', 'overviewDistribution']) load(name, context);
  const render = () => vm.runInContext("overviewDistribution(target, '任务分布', '', parts)", context);
  render();
  assert.doesNotMatch(target.innerHTML, /\sstyle=/);
  assert.deepEqual(segments.map(segment => segment.style.width), ['75.00%', '25.00%', '0.00%']);

  parts[0].value = null;
  render();
  assert.equal(segments.length, 0);
  assert.match(target.innerHTML, /暂时无法读取数据/);
});

test('Flow page warning shows its own reason and screenshot without a generation task', () => {
  const incident = {id:'0123456789abcdef0123456789abcdef', phase:'login', has_screenshot:true};
  const context = vm.createContext({incident});
  for (const name of ['esc', 'flowLoginNotice', 'flowAccountReason', 'flowAccountNoticeMarkup']) load(name, context);
  const code = 'flowAccountNoticeMarkup(flowAccountReason({flow_page_incident:incident}, {}, {}, null), incident)';
  const warning = vm.runInContext(code, context);
  assert.match(warning, /核对登录时检测到异常活动/);
  assert.match(warning, /\/api\/flow-warning-screenshots\/0123456789abcdef0123456789abcdef\.png/);
  assert.match(warning, /<form method="post" action="\/api\/flow-warning-screenshots\/0123456789abcdef0123456789abcdef\/view" target="_blank"/);
  assert.equal((warning.match(/<button\b/g) || []).length, 1);
  assert.doesNotMatch(warning, /已阅，销毁截图/);
  incident.has_screenshot = false;
  assert.match(vm.runInContext(code, context), /本次未保存截图/);
  incident.destroyed = true;
  const destroyed = vm.runInContext(code, context);
  assert.match(destroyed, /等待人工核查/);
  assert.doesNotMatch(destroyed, /<img|<form|截图/);
});

test('opening the original removes the thumbnail immediately and survives a stale refresh', async () => {
  const id = '123456789abc';
  const button = {disabled:false};
  let removed = 0;
  let drawn = 0;
  let status = 503;
  const canvas = {hidden:true, getContext:()=>({drawImage(){drawn++;}})};
  const message = {hidden:false};
  const viewer = {open:true, querySelector:selector=>selector === 'canvas' ? canvas : message};
  const localStorage = {setItem(key, value){ this[key]=value; }};
  const form = {dataset:{flowScreenshot:id}, action:'/api/flow-warning-screenshots/'+id+'/view',
    querySelector:()=>button, remove:()=>{removed++;}};
  const event = {target:{closest:()=>form}, preventDefault(){}};
  const context = vm.createContext({id,event,
    URLSearchParams, AbortSignal, localStorage, viewedFlowScreenshotsKey:'flowViewedScreenshots',
    showFlowScreenshotViewer:()=>viewer,
    createImageBitmap:async ()=>({width:192,height:100,close(){}}),
    accountActionsInFlight:new Set(),
    fetch:async (path, options)=>{
      assert.equal(path, form.action);
      assert.equal(options.body.toString(), 'view=original');
      return {status, ok:status===200, blob:async()=>({type:'image/png'})};
    }
  });
  for (const name of ['esc','markFlowScreenshotViewed','flowAccountNoticeMarkup','openFlowScreenshot']) load(name, context);
  await vm.runInContext('openFlowScreenshot(event)', context);
  assert.equal(removed, 0);
  const render = () => vm.runInContext("flowAccountNoticeMarkup({label:'Flow 失败原因', text:'生成失败'}, {id})", context);
  assert.match(render(), /<img/);
  status = 200;
  await vm.runInContext('openFlowScreenshot(event)', context);
  assert.equal(removed, 1);
  assert.equal(drawn, 1);
  assert.equal(canvas.hidden, false);
  assert.deepEqual(JSON.parse(localStorage.flowViewedScreenshots), [id]);
  assert.match(render(), /生成失败/);
  assert.doesNotMatch(render(), /<form|<img|截图/);
});

test('Flow preflight mismatch explains why the account is blocked without reusing an old screenshot', () => {
  const context = vm.createContext({});
  for (const name of ['esc', 'flowLoginNotice', 'flowAccountReason', 'flowAccountNoticeMarkup']) load(name, context);
  const message = vm.runInContext(`
    const reason = flowAccountReason({flow_preflight_reasons:['profile_languages_mismatch', 'system_timezone_mismatch']}, {}, {}, null);
    flowAccountNoticeMarkup(reason, {id:'123456789abc'});
  `, context);
  assert.match(message, /浏览器语言与账号设置不一致/);
  assert.match(message, /Ubuntu 时区与账号设置不一致/);
  assert.doesNotMatch(message, /warning-screenshots/);
});

test('Flow card retains the pending task reason after its screenshot has been viewed', () => {
  const taskId = '0760b4238cd3c462';
  const account = {profile:'a',flow_login:'verified'};
  const window = {profile:'a',task_id:taskId,state:'result_unknown',stage:'submitted'};
  const snapshot = {flow_coordination:{windows:[window]},
    tasks:[{source_id:taskId,source_profile:'a',kind:'video',status:'interrupted'}]};
  const context = vm.createContext({account,snapshot,screenshot:{task_id:taskId,destroyed:true}});
  for (const name of ['esc','flowLoginNotice','flowAccountReason','flowAccountNoticeMarkup']) load(name,context);
  const render = () => vm.runInContext("flowAccountNoticeMarkup(flowAccountReason(account,snapshot,{},'binding'),screenshot)",context);
  assert.match(render(), /原任务结果待核对.*已提交的视频任务 0760b4238cd3c462 尚未取回结果/);
  assert.match(render(), /重新核对原项目页/);
  assert.doesNotMatch(render(), /截图|<img/);
  window.stage = 'submitting';
  assert.match(render(), /提交结果还需核对/);
  assert.doesNotMatch(render(), /已提交/);
});

test('Flow reports a verified Google challenge before stale balances and clears it when the editor is ready', () => {
  const account = {profile:'a',flow_login:'verified',flow_health:'attention',flow_balance_fresh:false,
    flow_balance_error:'未找到该账号登记的 Flow 固定任务页',flow_risk_known:true,flow_pacing_known:true};
  const snapshot = {flow_state:{available:true}, real_accounts:{available:true,items:[account]},
    flow_coordination:{desktop_keyboard_ready:true,window_lifecycle_available:true,window_bindings_available:true,
      windows:[{profile:'a',state:'idle'}],window_lifecycle:[{profile:'a',unique_ok:1}],
      window_bindings:[{profile:'a',binding_state:'verified'}]}};
  const checks = {accounts:{a:'verification_required'}};
  const context = vm.createContext({account,snapshot,checks,flowReadinessObservation:null,flowWindowIssue:()=>null});
  for (const name of ['flowLoginNotice','accountIssues','flowGovernance','auditFlowAccounts','flowAccountReason','flowOccupiedSlots']) load(name,context);
  const row = () => vm.runInContext('auditFlowAccounts(snapshot,{available:true,active:0,maximum:1},checks,1)[0]',context);
  assert.equal(row().issues[0].title,'需要用户登录');
  assert.equal(row().status,'blocked');
  assert.match(vm.runInContext("flowAccountReason(account,snapshot,{},'verification_required').text",context), /Ubuntu 浏览器完成 Google 验证/);
  assert.equal(vm.runInContext("flowAccountReason(account,snapshot,{},'login').label",context), '需要用户登录');
  assert.match(vm.runInContext("flowAccountReason(account,snapshot,{},'login').text",context), /重新登录 Google.*再点「Flow 一键就绪」/);
  assert.equal(vm.runInContext("flowAccountReason(account,snapshot,{},'flow_landing').label",context), '需要用户登录');
  assert.equal(vm.runInContext("flowLoginNotice('load_failed')",context),null);
  for (const loginPage of ['login', 'flow_landing']) {
    checks.accounts.a = loginPage;
    assert.equal(row().issues[0].title,'需要用户登录');
    assert.equal(row().status,'blocked');
  }
  checks.accounts.a = 'ok';
  assert.equal(row().issues.length,1);
  assert.equal(row().issues[0].title,'任务页已就绪，积分待核对');
  assert.equal(row().status,'blocked');
  account.flow_balance_fresh = true;
  account.flow_balance = 1050;
  account.flow_health = 'ready';
  assert.equal(row().status,'ready');
});

test('Flow card distinguishes missing bindings from automatic credit updates', () => {
  const account = {profile:'a', flow_login:'verified', flow_balance_fresh:false};
  const row = {status:'blocked', issues:[{key:'flow_binding',title:'任务窗口绑定待核对'},
    {key:'flow_balance',title:'未找到该账号登记的 Flow 固定任务页，保留上次余额'}]};
  const context = vm.createContext({account, row});
  for (const name of ['esc','flowLoginNotice','flowAccountReason','flowAccountNoticeMarkup']) load(name,context);
  for (const page of ['binding','project',null]) {
    context.page = page;
    const reason = vm.runInContext('flowAccountReason(account,{},row,page)',context);
    assert.equal(reason.showOnCard,true);
    assert.equal(reason.label,'请打开原 Flow 项目');
    assert.match(reason.text,/如果 Google 显示登录页.*重新登录.*点「Flow 一键就绪」/);
    assert.doesNotMatch(reason.text,/任务窗口绑定待核对|保留上次余额/);
  }
  row.recoveryFailed = true;
  assert.match(vm.runInContext("flowAccountReason(account,{},row,'unique').text",context),
    /有多个标签页，无法安全确认任务页/);
  assert.match(vm.runInContext("flowAccountReason(account,{},row,'project').text",context),
    /当前页面与登记项目不匹配/);
  delete row.recoveryFailed;
  const blocked = vm.runInContext("flowAccountReason(account,{},row,'ok')",context);
  assert.equal(blocked.label,'暂不可用原因');
  row.issues.shift();
  const balance = vm.runInContext("flowAccountReason(account,{},row,'ok')",context);
  assert.equal(balance.label,'积分待更新');
  assert.equal(balance.balancePending,true);
  assert.match(balance.text,/空闲时自动更新积分/);
  assert.doesNotMatch(balance.text,/登录|一键就绪/);
  account.flow_balance_error='Flow 积分暂未显示';
  const failed = vm.runInContext("flowAccountReason(account,{},row,'ok')",context);
  assert.equal(failed.label,'积分读取待复查');
  assert.match(failed.text,/积分暂未显示.*自动重试/);
  account.flow_risk_paused=true;
  assert.notEqual(vm.runInContext("flowAccountReason(account,{},row,'binding').showOnCard",context),true);
});

test('overview shows fresh Neon and Opus quotas from their own providers and enrolled accounts', () => {
  const now = 1800000000;
  const shared = {};
  const breakdown = {};
  const target = {
    querySelector: selector => selector === 'details[open]' ? null : {addEventListener() {}},
    querySelectorAll: () => [],
    contains: () => false,
    setAttribute() {}
  };
  const accounts = {
    hydrogen: {status:'ok', checked_at:now-30,
      five_hour:{remaining_percent:100}, weekly:{remaining_percent:60}},
    neon: {status:'ok', checked_at:now-60, five_hour:{remaining_percent:75}},
    carbon: {status:'ok', checked_at:now-60,
      five_hour:{remaining_percent:50}, weekly:{remaining_percent:30}},
    flash: {status:'ok', checked_at:now-60,
      five_hour:{remaining_percent:0}, weekly:{remaining_percent:100}},
    stale: {status:'ok', checked_at:now-601,
      five_hour:{remaining_percent:90}, weekly:{remaining_percent:100}},
    unread: {status:'unavailable'}
  };
  const context = vm.createContext({
    $: id => ({geminiQuotaOverview:target, geminiSharedQuota:shared, geminiQuotaBreakdown:breakdown})[id],
    document: {},
    state: {},
    dateTime: value => String(value),
    Date: {now: () => now * 1000},
    officialQuotaReadFailed: false,
    officialQuotaRequest: null,
    officialQuotaData: {
      accounts,
      advanced_pool: {
        total_accounts: 3,
        accounts: {
          hydrogen: {...accounts.hydrogen,models:['gemini-4-hydrogen-medium','gemini-4-neon-high','gemini-helium-high','gemini-helium-low']},
          neon: {...accounts.neon,models:['gemini-4-neon-high','claude-opus-5-5-high'],
            partner_quota:{five_hour:{remaining_percent:0},weekly:{remaining_percent:90}}},
          carbon: {...accounts.carbon,models:['gemini-4-carbon-medium','claude-opus-5-5-low'],
            partner_quota:{five_hour:{remaining_percent:80}}},
          stale: {...accounts.stale,models:['claude-opus-5-5-medium'],
            partner_quota:{five_hour:{remaining_percent:100},weekly:{remaining_percent:100}}}
        }
      }
    }
  });
  for (const name of ['esc', 'savedQuotaValue', 'renderOfficialQuota']) load(name, context);
  vm.runInContext('renderOfficialQuota()', context);
  const cards = shared.innerHTML.split('</article>');
  assert.equal(cards.length,4);
  assert.match(cards[0], /Gemini 4 Neon · 共享额度[^]*?aria-valuenow="87\.5"[^]*?>2 \/ 2 个账号已读/);
  assert.match(cards[0], /每周额度<\/span><strong>60%[^]*?>1 \/ 2 个账号已读/);
  assert.match(cards[1], /Gemini Helium · 共享额度[^]*?aria-valuenow="100"[^]*?>1 \/ 1 个账号已读/);
  assert.match(cards[2], /Claude Opus 5\.5 · 共享额度[^]*?aria-valuenow="40"[^]*?>2 \/ 3 个账号已读/);
  assert.match(cards[2], /每周额度<\/span><strong>90%[^]*?>1 \/ 3 个账号已读/);
  assert.match(breakdown.innerHTML, /账号额度明细/);
  context.officialQuotaReadFailed = true;
  vm.runInContext('renderOfficialQuota()', context);
  assert.equal((shared.innerHTML.match(/<strong>待读取<\/strong>/g) || []).length, 6);
  assert.doesNotMatch(shared.innerHTML, /aria-valuenow|个账号已读/);
});

test('overview calculates separate success rates from confirmed Flow and Gemini results', () => {
  function metric() {
    const bar = {style:{}};
    return {bar, querySelector:() => bar};
  }
  const flow = metric();
  const gemini = metric();
  const snapshot = {
    flow_state:{available:true},
    tasks:[{kind:'image',status:'succeeded'},{kind:'video',status:'failed'},
      {kind:'image',status:'queued'},{kind:'quote',status:'failed'}],
    gemini_stats:{official_outcomes:{completed:4842,failed:20},total:{completed:9,failed:99}}
  };
  const context = vm.createContext({snapshot, $: id => ({flowSuccessOverview:flow,geminiSuccessOverview:gemini})[id]});
  for (const name of ['esc','renderSuccessRate','renderOverviewSuccess']) load(name,context);
  vm.runInContext('renderOverviewSuccess(snapshot)',context);
  assert.match(flow.innerHTML, /Flow 成功率[^]*?<strong>50%<\/strong>[^]*?1 成功 · 1 失败/);
  assert.equal(flow.bar.style.width,'50%');
  assert.match(gemini.innerHTML, /Gemini 成功率[^]*?<strong>99\.59%<\/strong>[^]*?4,842 成功 · 20 失败/);
  snapshot.gemini_stats.official_outcomes = {completed:0,failed:2};
  vm.runInContext('renderOverviewSuccess(snapshot)',context);
  assert.match(gemini.innerHTML, /<strong>0%<\/strong>/);
  vm.runInContext('renderOverviewSuccess(null)',context);
  assert.match(flow.innerHTML, /暂无已确认结果/);
  assert.doesNotMatch(flow.innerHTML, /aria-valuenow/);
});

test('the two concurrency meters update independently and clear unavailable counts', () => {
  function meter() {
    const values = {};
    return {values, firstElementChild:{style:{}}, classList:{toggle(){}},
      setAttribute(key,value) {values[key]=value;}, removeAttribute(key) {delete values[key];}};
  }
  const flow = meter(), gemini = meter();
  const flowText = {}, geminiText = {};
  const context = vm.createContext({$: id => ({
    flowConcurrencyMeter:flow,geminiConcurrencyMeter:gemini,flowConcurrencyUsageText:flowText,geminiConcurrencyUsageText:geminiText
  })[id]});
  load('renderConcurrencyUsage',context);
  const render = (...args) => context.renderConcurrencyUsage(...args);
  render('flow', 2, 5, false, ' · 视频跟进 1');
  render('gemini', 7, 50, false, ' · 排队 3');
  assert.equal(flow.firstElementChild.style.width,'40%');
  assert.equal(flowText.textContent,'占用 2 / 5 · 视频跟进 1');
  assert.equal(gemini.firstElementChild.style.width,'14%');
  assert.equal(gemini.values['aria-valuenow'],'7');
  assert.equal(geminiText.textContent,'占用 7 / 50 · 排队 3');
  render('flow');
  assert.equal(flow.values['aria-valuenow'],undefined);
  assert.equal(flowText.textContent,'并发暂不可读取');
  assert.equal(gemini.values['aria-valuenow'],'7');
});

test('Gemini account avatars distinguish Neon and Carbon independently', () => {
  const context = vm.createContext({});
  load('esc', context);
  load('accountAvatarMarkup', context);
  const render = families => vm.runInContext(`accountAvatarMarkup('account', ${JSON.stringify(families.map(family => ({family})))})`, context);
  const neon = 'gemini-4-neon';
  const carbon = 'gemini-4-carbon';
  assert.match(render([neon]), /class="account-avatar has-gemini-neon"[^>]+aria-label="可用模型：Gemini 4 Neon"/);
  assert.match(render([carbon]), /class="account-avatar has-gemini-carbon"[^>]+aria-label="可用模型：Gemini 4 Carbon"/);
  assert.match(render([carbon, neon]), /class="account-avatar has-gemini-neon has-gemini-carbon"[^>]+aria-label="可用模型：Gemini 4 Neon、Gemini 4 Carbon"/);
  for (const families of [[], ['gemini-3.8-flash'], ['gemini-4-hydrogen']]) {
    assert.match(render(families), /class="account-avatar" aria-hidden="true"/);
  }
});

test('Gemini quota blocks show automatic recovery while Google verification stays available', () => {
  const now = 1800000000;
  const context = vm.createContext({});
  for (const name of ['geminiQuotaCooldown', 'geminiCardStatus']) load(name, context);
  const render = (quota, recovery, blocked = true) => context.geminiCardStatus(!blocked, blocked, quota, now, recovery);
  const empty = {status:'ok', checked_at:now-10, five_hour:{remaining_percent:0}, weekly:{remaining_percent:0}};
  assert.equal(render(empty, 'waiting').label, '额度冷却中');
  assert.equal(render(empty, 'waiting').attention, false);
  assert.equal(render(empty, 'waiting').automaticQuotaRecovery, true);
  assert.equal(render(null, 'waiting').label, '额度或频率受限 · 等待读取确认');
  assert.equal(render(null, 'checking').label, '正在核对额度');
  const full = {status:'ok', checked_at:now-10, five_hour:{remaining_percent:100}, weekly:{remaining_percent:100}};
  assert.equal(render(full, 'waiting').label, '调用受限 · 等待复查');
  assert.equal(render(full, 'checking').label, '正在复查调用');
  assert.equal(render(full, null, false).label, '可调用');
  assert.equal(render({status:'verification_required'}, 'waiting').label, 'Google 验证限制 · 非额度耗尽');
  assert.equal(render({status:'authorization_required'}, 'waiting').automaticQuotaRecovery, undefined);
  assert.equal(render({status:'eligibility_failed'}, 'waiting').label, 'Google 资格检查失败 · 未确认封禁');
  const partial = {status:'ok', checked_at:now-601, weekly:{remaining_percent:0, reset_at:now+300}};
  assert.equal(render(partial, 'checking').label, '额度冷却中');
  assert.equal(render(partial, 'checking').attention, false);
  partial.weekly.reset_at = now-1;
  assert.equal(render(partial, 'waiting').label, '额度重置待复查');
  assert.equal(render(partial, 'waiting').attention, false);
  assert.equal(context.geminiCardStatus(false, true, {status:'network_error'}, now, 'waiting').label, '额度读取网络失败 · 无法判断额度或封禁');
  assert.equal(render(null, null, false).label, '可调用');
});

test('Gemini verification posts the clicked account and shows a missing Google link on that card', async () => {
  const feedback = new Map(), calls = [];
  const context = vm.createContext({
    state:{view:'accounts'}, geminiVerificationFeedback:feedback, geminiVerificationInFlight:new Set(),
    renderAccounts(){}, refreshOfficialQuota:async()=>{}, refreshChannelStatus:async()=>{},
    async postJson(path, body) {
      calls.push([path, body.account]);
      return {state:'stopped', account_key:'account-a', reason:'verification_entry_missing'};
    }
  });
  for (const name of ['geminiVerificationMessage','startGeminiVerification']) load(name, context);
  await context.startGeminiVerification('account-a');
  assert.deepEqual(calls, [['/api/official-quota/verify','account-a']]);
  assert.equal(feedback.get('account-a'), 'Google 要求验证，但本次没有返回可打开的验证链接。');
  assert.equal(context.geminiVerificationInFlight.size,0);
});

test('live quota bars preserve zero, exact percentages and unknown values', () => {
  const context = vm.createContext({officialQuotaReadFailed: false, dateTime: String});
  for (const name of ['esc', 'savedQuotaValue', 'accountOfficialQuotaMarkup']) load(name, context);
  const render = value => {
    context.officialQuotaData = {accounts: {sample: {
      status: 'ok', checked_at: Date.now()/1000, weekly_only: true, weekly: {remaining_percent: value}
    }}};
    return context.accountOfficialQuotaMarkup('sample').html;
  };
  for (const value of [0, 47.5, 100]) assert.ok(render(value).includes('value="' + value + '"'));
  for (const bad of [null, undefined, -1, 101, NaN]) {
    const result = render(bad);
    assert.match(result, /尚未读取/);
    assert.doesNotMatch(result, /<progress/);
  }
});

test('dates reuse their formatter and leave invalid timestamps unknown', () => {
  let created = 0;
  const context = vm.createContext({Intl: {DateTimeFormat: class extends Intl.DateTimeFormat {
    constructor(...args) { super(...args); created++; }
  }}});
  load('dateTime', context);
  const expected = new Intl.DateTimeFormat('zh-CN', {year:'numeric', month:'2-digit', day:'2-digit',
    hour:'2-digit', minute:'2-digit', hour12:false});
  for (const ts of [0, 1700000000, 1800000200])
    assert.equal(context.dateTime(ts), expected.format(new Date(ts * 1000)));
  for (const ts of [null, '0', NaN, Infinity, Number.MAX_VALUE]) assert.equal(context.dateTime(ts), '时间未知');
  assert.equal(created, 1);
});

test('account cards preserve project order, generation tasks and the first pending review per profile', () => {
  const context = vm.createContext({});
  load('accountFlowRows', context);
  const snapshot = {
    projects: [{source_profile:'a',id:2}, {source_profile:'b',id:3}, {source_profile:'a',id:1}],
    tasks: [{source_profile:'b',kind:'image'}, {source_profile:'a',kind:'sync'}, {source_profile:'a',kind:'video'}],
    flow_coordination: {windows: [
      {profile:'a',state:'ready',task_id:'old'}, {profile:'a',state:'result_unknown',task_id:'active'},
      {profile:'a',state:'result_unknown',task_id:'later'}, {profile:'b',state:'result_unknown'}
    ]}
  };
  const groups = context.accountFlowRows(snapshot);
  assert.deepEqual(Array.from(groups.projectsByProfile.get('a'), item => item.id), [2, 1]);
  assert.deepEqual(Array.from(groups.tasksByProfile.get('a'), item => item.kind), ['video']);
  assert.deepEqual(Array.from(groups.tasksByProfile.get('b'), item => item.kind), ['image']);
  assert.equal(groups.reviewByProfile.get('a').task_id, 'active');
  assert.equal(groups.reviewByProfile.has('b'), false);
  assert.equal(context.accountFlowRows(null).tasksByProfile.size, 0);
});

test('overview background updates share the music read and respect the one-minute interval', async () => {
  let now = 1800000000000, reads = 0;
  const noop = () => {};
  const context = vm.createContext({
    Date: {now: () => now}, viewReads: new Map(), musicStatusReadAt: now,
    officialQuotaData: null, officialQuotaReadAt: now, OFFICIAL_QUOTA_SYNC_MS: 15000,
    refreshMusicStatus() { context.musicStatusReadAt = now; reads++; },
    refreshOfficialQuota: noop, refreshChannelStatus: noop, refreshFlowReadinessStatus: noop,
    refreshDispatchConcurrency: noop, refreshGeminiConcurrency: noop,
    refreshServiceActivations: noop, refreshGovernanceCases: noop
  });
  load('readViewOnce', context);
  load('syncVisiblePage', context);
  const sync = async background => {
    context.syncVisiblePage('overview', background);
    context.syncVisiblePage('overview', background);
    await Promise.all(context.viewReads.values());
  };
  await sync(true);
  assert.equal(reads, 0);
  now += 60000;
  await sync(true);
  assert.equal(reads, 1);
  await sync(false);
  assert.equal(reads, 2);
});

test('Flow waits for the background repair even if another pass owns the repair lock', async () => {
  const initial = {accounts:{first:'binding',second:'project'},recovery:{first:'failed',second:'pending'}};
  let calls = 0;
  const context = vm.createContext({
    state:{snapshotFresh:true}, initial, autoFlowRecovery:null,
    flowReadinessObservation:{pageChecks:initial,dispatch:{available:true}},
    rememberFlowReadiness:()=>assert.fail('a busy repair worker has not supplied an outcome'),
    postJson:async () => {
      calls++;
      throw Object.assign(new Error('repair in progress'), {status:409});
    },
  });
  load('autoRecoverFlowPages',context);
  vm.runInContext('autoRecoverFlowPages(initial); autoRecoverFlowPages(initial);',context);
  await context.autoFlowRecovery;
  assert.equal(calls,1);
  assert.equal(context.flowReadinessObservation.pageChecks.recovery.second,'pending');
  vm.runInContext("autoRecoverFlowPages({recovery:{first:'failed',second:'waiting'}})",context);
  assert.equal(context.autoFlowRecovery,null);
});

test('Flow card waits through local recovery, reports exhaustion, and clears a stale warning on success', () => {
  const account = {profile:'a', flow_login:'verified', flow_health:'ready', flow_balance:1000,
    flow_balance_fresh:true, flow_risk_known:true, flow_pacing_known:true};
  const snapshot = {checked_at:10, flow_state:{available:true}, real_accounts:{available:true,items:[account]},
    flow_coordination:{desktop_keyboard_ready:true,windows:[],window_lifecycle:[],window_bindings:[]}};
  const checks = {accounts:{a:'binding'}, recovery:{a:'pending'}};
  const context = vm.createContext({account,snapshot,checks,flowReadinessObservation:null,flowWindowIssue:()=>null});
  for (const name of ['flowLoginNotice','accountIssues','flowGovernance','auditFlowAccounts','flowAccountReason','flowOccupiedSlots']) load(name,context);
  const row = () => vm.runInContext('auditFlowAccounts(snapshot,{available:true,active:0,maximum:1},checks,11)[0]',context);
  const reason = () => {
    context.row = row();
    return vm.runInContext('flowAccountReason(account,snapshot,row,row.page)',context);
  };
  assert.equal(row().status,'checking');
  assert.equal(row().issues.length,0);
  assert.equal(reason().label,'自动恢复中');
  checks.accounts.a = 'flow_landing';
  assert.equal(reason().label,'自动恢复中');
  checks.accounts.a = 'verification_required';
  assert.equal(reason().label,'需要用户登录');
  checks.accounts.a = 'keyring_locked';
  for (const state of ['pending', 'failed', undefined]) {
    checks.recovery.a = state;
    assert.equal(row().status, 'blocked');
    assert.equal(row().recovering, false);
    assert.equal(row().recoveryFailed, false);
    assert.equal(reason().label, 'Ubuntu 密钥环已锁定');
    assert.match(reason().text, /密码和密钥.*解锁.*自动复查/);
    assert.doesNotMatch(reason().text, /3 次|一键就绪|重新登录/);
  }
  checks.accounts.a = 'binding';
  for (const [state, label] of [['memory_pressure', /内存不足/], ['gemini_pending', /Gemini 任务/]]) {
    checks.recovery.a = state;
    assert.equal(row().status, 'checking');
    assert.equal(reason().label, '等待自动恢复');
    assert.match(reason().text, label);
    assert.doesNotMatch(reason().text, /3 次/);
  }
  checks.recovery.a = 'failed';
  assert.equal(row().status,'blocked');
  assert.match(reason().text,/3 次.*一键就绪/);
  checks.accounts.a = 'ok';
  checks.recovery = {};
  assert.equal(row().status,'ready');
  assert.equal(reason(),null);
});

test('Gemini accounts show both reset dates even when quota remains', () => {
  const now = 1800000000;
  const context = vm.createContext({
    Date: {now: () => now * 1000}, dateTime: value => '日期' + value,
    officialQuotaReadFailed: false, governanceAudits: {},
    officialQuotaData: {accounts: {sample: {status: 'ok', checked_at: now - 60,
      five_hour: {remaining_percent: 72, reset_at: now + 300},
      weekly: {remaining_percent: 60, reset_at: now - 60}}}},
  });
  for (const name of ['esc', 'savedQuotaValue', 'accountOfficialQuotaMarkup']) load(name, context);
  const markup = () => vm.runInContext("accountOfficialQuotaMarkup('sample').html", context);
  assert.match(markup(), /title="5 小时共享额度 · 恢复 日期1800000300"/);
  assert.match(markup(), /title="每周共享额度 · 恢复时间待官方更新"/);
  assert.match(markup(), /class="account-quota-reset">重置 日期1800000300<\/small>/);
  assert.match(markup(), /class="account-quota-reset">已到重置时间 日期1799999940<\/small>/);
  context.officialQuotaData.accounts.sample.checked_at = now - 601;
  assert.match(markup(), /title="5 小时共享额度 · 恢复 日期1800000300（上次读取）"/);
  const starterQuota = context.officialQuotaData.accounts.sample;
  starterQuota.weekly_only = true;
  delete starterQuota.five_hour;
  assert.doesNotMatch(markup(), /5 小时/);
  assert.match(markup(), /每周共享额度/);
});

test('a missing Gemini quota is neutral, and a confirmed zero stays visible', () => {
  const now = 1800000000;
  const context = vm.createContext({
    Date: {now: () => now * 1000}, dateTime: value => '日期' + value, officialQuotaReadFailed: false,
    officialQuotaData: {accounts: {}},
  });
  for (const name of ['esc', 'savedQuotaValue', 'accountOfficialQuotaMarkup']) load(name, context);
  const show = row => {
    context.officialQuotaData.accounts.account = row;
    return vm.runInContext("accountOfficialQuotaMarkup('account')", context);
  };
  for (const status of ['not_read']) {
    const {message, html} = show({status});
    assert.equal(message, '额度暂未获取');
    assert.doesNotMatch(html, /<progress/);
  }
  context.officialQuotaData.auto_refresh_seconds = 3600;
  const pending = {status:'verification_required',checked_at:now-3600};
  assert.match(show(pending).html,/上次查额 日期1799996400 · 每小时复查/);
  assert.match(show({...pending,rechecked_at:now,recheck_status:'network_error'}).html,/复查未确认 日期1800000000 · 每小时复查/);
  assert.doesNotMatch(show({status:'ok',checked_at:now,weekly:{remaining_percent:100}}).html,/每小时复查/);
  assert.equal(show({status:'unavailable'}).message, '额度未返回，无法判断额度或封禁');
  assert.equal(show({status:'network_error'}).message, '额度读取网络失败，无法判断额度或封禁');
  assert.equal(show({status:'eligibility_failed'}).message, 'Google 资格检查失败，未确认账号封禁');
  const partial = show({status: 'ok', checked_at: now, five_hour: {remaining_percent: 0}});
  assert.equal(partial.message, '部分额度待读取');
  assert.match(partial.html, /<progress[^>]*max="100" value="0"/);
  assert.match(partial.html, /每周<\/span><strong>待读取/);
  assert.equal(partial.html.match(/class="account-quota-reset">重置时间待官方更新<\/small>/g)?.length, 2);
  const depleted = {status:'ok', checked_at:now, weekly:{remaining_percent:0, reset_at:now+300}};
  assert.match(show(depleted).html, /class="account-quota-reset">重置 日期1800000300<\/small>/);
  depleted.weekly.reset_at = now-1;
  assert.match(show(depleted).html, /class="account-quota-reset">已到重置时间 日期1799999999<\/small>/);
  const stale = show({status: 'ok', checked_at: now - 601, weekly: {remaining_percent: 100}});
  assert.match(stale.message, /上次读取.*部分额度待读取/);
  assert.match(stale.html, /5 小时<\/span><strong>待读取/);
  assert.match(stale.html, /每周<\/span><strong>100%/);
  assert.match(stale.html, /<progress[^>]*value="100"/);
  const ranged = show({status:'ok', checked_at:now, five_hour:{remaining_percent:74}, weekly:{remaining_percent:94.5}});
  assert.match(ranged.html, /<progress[^>]*value="74"/);
  assert.match(ranged.html, /<progress[^>]*value="94\.5"/);
  assert.doesNotMatch(ranged.html, /style=/);
  assert.match(show({status: 'authorization_required'}).message, /重新授权/);
});

test('an open account page re-reads saved Gemini quota after its initial load', async () => {
  let now = 1800000000000;
  let quotaReads = 0, activityReads = 0;
  const noop = () => {};
  const context = vm.createContext({
    Date: {now: () => now}, viewReads: new Map(),
    officialQuotaData: {refreshing: false}, officialQuotaReadAt: now, OFFICIAL_QUOTA_SYNC_MS: 15000,
    refreshOfficialQuota: () => { quotaReads++; },
    refreshChannelStatus: noop, refreshFlowReadinessStatus: noop, refreshGovernanceCases: noop,
    refreshGeminiActivity: () => { activityReads++; }, refreshActivation: noop,
    accountPoolService: 'flow',
  });
  load('readViewOnce', context);
  load('syncVisiblePage', context);
  const sync = async () => {
    vm.runInContext("syncVisiblePage('accounts', true)", context);
    await Promise.all(context.viewReads.values());
  };
  await sync();
  assert.equal(quotaReads, 0);
  assert.equal(activityReads, 0);
  context.accountPoolService = 'gemini';
  now += context.OFFICIAL_QUOTA_SYNC_MS;
  await sync();
  assert.equal(quotaReads, 1);
  assert.equal(activityReads, 1);
});

test('switching to Gemini and the account timer share one pending activity request', async () => {
  let calls = 0, release;
  const first = new Promise(resolve => { release = resolve; });
  const noop = () => {};
  const element = {prepend:noop, setAttribute:noop};
  const context = vm.createContext({
    $: () => element, accountDrag:{}, accountActionsInFlight:new Set(), accountPoolService:'flow',
    accountPoolTabs:[], state:{view:'accounts'}, viewReads:new Map(), renderAccounts:noop,
    refreshGeminiActivity: () => { calls++; return first; },
    refreshChannelStatus:noop, refreshFlowReadinessStatus:noop, refreshGovernanceCases:noop,
    refreshActivation:noop, refreshOfficialQuota:noop, officialQuotaData:null,
    officialQuotaReadAt:0, OFFICIAL_QUOTA_SYNC_MS:15000
  });
  for (const name of ['readViewOnce', 'syncVisiblePage', 'selectAccountPool']) load(name, context);
  context.selectAccountPool('gemini');
  context.syncVisiblePage('accounts', true);
  context.selectAccountPool('flow');
  context.selectAccountPool('gemini');
  await Promise.resolve();
  assert.equal(calls, 1);
  assert.ok(context.viewReads.has('accountActivity'));
  release();
  await Promise.all(context.viewReads.values());
  context.syncVisiblePage('accounts', true);
  await Promise.all(context.viewReads.values());
  assert.equal(calls, 2);
});

test('retained settings are read only on demand, with one request per setting', async () => {
  const requests = [];
  const target = {
    getAttribute(key) { return this[key]; },
    setAttribute(key, value) { this[key] = value; },
    removeAttribute(key) { delete this[key]; }
  };
  const context = vm.createContext({
    $: id => id === 'retainedSettings' ? target : null,
    getJson: async (url, opts) => {
      requests.push(url);
      assert.ok(opts.timeoutMs > 0);
      return url.endsWith('/poll') ? {enabled:false} : {enabled:true, time:'08:00'};
    }
  });
  load('readRetainedSettings', context);
  await Promise.all([context.readRetainedSettings(), context.readRetainedSettings()]);
  assert.deepEqual(requests, ['/api/account-activation/schedule', '/api/account-activation/poll']);
  assert.match(target.textContent, /每天定时 开启（08:00） · 轮询 关闭/);
  context.getJson = async () => { throw Error('offline'); };
  await context.readRetainedSettings();
  assert.match(target.textContent, /暂不可读取/);
  assert.equal(target['aria-busy'], undefined);
});

test('quota refresh keeps the card tooltip in sync with partial and complete data', () => {
  const now = 1800000000;
  const service = {
    querySelector: () => ({textContent:'可调用'}),
    setAttribute(name, value) { this[name] = value; }
  };
  const panel = {dataset:{accountQuota:'account'}, closest:()=>service};
  const row = {status:'ok', checked_at:now, weekly:{remaining_percent:100}};
  const context = vm.createContext({
    Date:{now:()=>now * 1000}, document:{querySelectorAll:()=>[panel]},
    officialQuotaReadFailed:false, officialQuotaData:{accounts:{account:row}},
  });
  for (const name of ['esc','savedQuotaValue','accountOfficialQuotaMarkup','renderAccountQuotas']) load(name, context);
  vm.runInContext('renderAccountQuotas()', context);
  assert.match(service.title, /部分额度待读取/);
  assert.equal(service['aria-label'], service.title);
  row.five_hour = {remaining_percent:0};
  vm.runInContext('renderAccountQuotas()', context);
  assert.equal(service.title, 'Gemini：可调用');
  assert.equal(service['aria-label'], service.title);
  assert.match(panel.innerHTML, /<progress[^>]*value="0"/);
});

test('Gemini readiness requests quota recovery and still finishes when quota is unavailable', async () => {
  const snapshot = {real_accounts: {available: true, items: []}};
  const channel = {available: true};
  const requests = [];
  const quotaReads = [];
  const context = vm.createContext({
    governanceAudits: {}, state: {view: 'accounts'}, officialQuotaData: null, channelReadFailed: false,
    async getJson(path) { return path === '/api/snapshot' ? snapshot : channel; },
    async postJson(path) {
      requests.push(path);
      if (path === '/api/gemini-readiness/models') return {items: []};
      return path === '/api/gemini-readiness' ? {readiness_probes: []} : {state: 'completed', completed: 0};
    },
    async refreshOfficialQuota(force) { quotaReads.push(force); return null; },
    auditGeminiAccounts: () => [{status: 'ready'}],
    renderGovernance() {}, renderAccountQuotas() {}, refreshGovernanceCases: async () => {},
  });
  load('watchGeminiModelChecks', context);
  load('startGovernanceAudit', context);
  await vm.runInContext("startGovernanceAudit('gemini')", context);
  assert.deepEqual(quotaReads, [true]);
  assert.deepEqual(requests, ['/api/gemini-readiness', '/api/official-reauth/activate', '/api/gemini-readiness/models']);
  const audit = context.governanceAudits.gemini;
  assert.equal(audit.rows[0].status, 'ready');
  assert.equal(audit.error, '');
  assert.equal(audit.running, false);
  assert.ok(audit.checkedAt);
});

test('Gemini readiness shows each model independently with provenance and timing', () => {
  const context = vm.createContext({chatEffortLabels:{high:'高'}, geminiProbeReasons:{provider_unavailable:'上游暂不可用'},
    dateTime: ()=>'07:25'});
  for (const name of ['esc','geminiRecordModelLabel','renderGeminiModelChecks']) load(name, context);
  const html=context.renderGeminiModelChecks([
    {model:'gemini-4-carbon-high',status:'completed',source:'existing_call',finished:1000},
    {model:'gemini-4-neon-high',status:'failed',reason:'provider_unavailable'},
    {model:'gemini-4-hydrogen-high',status:'queued'},
  ],'account');
  assert.match(html,/型号验活 1\/3 通过 · 1 个进行中/);
  assert.match(html,/Gemini 4 Carbon · 高档 · 通过 · 复用真实调用 · 07:25/);
  assert.match(html,/Gemini 4 Neon · 高档 · 未通过 · 上游暂不可用/);
  assert.match(html,/Gemini 4 Hydrogen · 高档 · 排队中/);
});

test('Gemini readiness panel opens and its recheck does not ask Flow to run', async () => {
  const html = fs.readFileSync(path.join(__dirname, '..', 'packaging', 'ubuntu', 'snapshot', 'workbench', 'index.html'), 'utf8');
  const panel = html.match(/<section id="governanceDialog"[^>]+>[\s\S]*?<\/section>/)?.[0];
  assert.ok(panel);
  for (const id of ['governanceTitle', 'governanceStatus', 'governanceItems', 'governanceCheck', 'governanceRecords']) {
    assert.ok(panel.includes(`id="${id}"`));
  }
  const calls = [];
  const governanceDialog = {hidden: true, scrollIntoView() { calls.push('scroll'); }};
  const context = vm.createContext({
    governanceService: 'gemini', governanceError: '', governanceDialog, governanceAudits: {},
    renderGovernance() { calls.push('render'); },
    async startGovernanceAudit(service) { calls.push(service); },
    async refreshGovernanceCases() {},
    async postJson(url) { calls.push(url); },
    button: {id: 'governanceCheck', dataset: {}},
  });
  load('openGovernance', context);
  load('handleGovernanceClick', context);
  await vm.runInContext("handleGovernanceClick({target: {closest: () => button}})", context);
  assert.equal(governanceDialog.hidden, false);
  assert.deepEqual(calls, ['scroll', 'render', 'gemini']);
});

test('Gemini readiness rechecks after login and keeps the authorization result visible', async () => {
  const snapshot = {real_accounts: {available: true, items: []}};
  const channel = {available: true, accounts: []};
  const requests = [];
  const renders = [];
  const context = vm.createContext({
    governanceAudits: {}, state: {view: 'accounts'}, officialQuotaData: null, channelReadFailed: false,
    setTimeout(callback) { callback(); },
    async getJson(path) {
      if (path === '/api/snapshot') return snapshot;
      if (path === '/api/official-reauth/activate') return {state: 'completed', completed: 1, total: 1};
      return channel;
    },
    async postJson(path) {
      requests.push(path);
      if (path === '/api/official-reauth/activate') return {state: 'waiting', email: 'a@example.test', completed: 0, total: 1};
      if (path === '/api/gemini-readiness?scope=recoverable') {
        channel.accounts = [{account_key: 'account', latest_probe: {request_id: 'followup', status: 'completed'}}];
        return {readiness_probes: [{account_key: 'account', request_id: 'followup'}]};
      }
      if (path === '/api/gemini-readiness/models') return {items: []};
      return {readiness_probes: []};
    },
    async refreshOfficialQuota() { return null; },
    auditGeminiAccounts: (_snapshot, _channel, _quota, expected) => [{request: expected.get('account')}],
    renderGovernance() {
      const audit = context.governanceAudits.gemini;
      renders.push([audit.authorization?.state, audit.checkingAfterAuthorization]);
    },
    renderAccountQuotas() {},
    async refreshGovernanceCases() {},
  });
  load('watchGeminiModelChecks', context);
  load('startGovernanceAudit', context);
  await vm.runInContext("startGovernanceAudit('gemini')", context);
  assert.deepEqual(requests, ['/api/gemini-readiness', '/api/official-reauth/activate', '/api/gemini-readiness?scope=recoverable', '/api/gemini-readiness/models']);
  assert.ok(renders.some(([state]) => state === 'waiting'));
  assert.ok(renders.some(([, checking]) => checking === true));
  const audit = context.governanceAudits.gemini;
  assert.equal(audit.authorization.completed, 1);
  assert.equal(audit.rows[0].request, 'followup');
  assert.equal(audit.running, false);
});

test('Gemini removal requires confirmation and then excludes the account from selection', async () => {
  const target = {key: 'flow-account-a', email: 'a@example.test', gemini_registered: true, gemini: 'verified'};
  const other = {key: 'flow-account-b', email: 'b@example.test', gemini: 'verified'};
  const state = {view: 'accounts', snapshot: {real_accounts: {available: true, items: [target, other]}}};
  const feedback = {textContent: ''};
  const calls = [];
  let confirmed = false;
  const context = vm.createContext({
    state, button: {dataset: {removeGemini: 'a'}, disabled: false}, accountActionsInFlight: new Set(),
    accountOrderOverride: ['a', 'b'],
    window: {confirm(message) { assert.match(message, /a@example\.test/); return confirmed; }},
    $() { return feedback; },
    async postJson(path, body) { calls.push({path, account: body.account, confirmed: body.confirmed}); return {removed: true, message: '已删除'}; },
    async refresh() {}, async refreshChannelStatus() {}, async refreshOfficialQuota() {}, renderAccounts() {},
    select: {value: 'a', dataset: {}, options: [{value: 'auto'}, {value: 'b'}]},
  });
  for (const name of ['esc', 'removeGeminiAccountFromPanel', 'geminiAccountAvailability', 'renderGeminiAccountOptions'])
    load(name, context);
  await vm.runInContext('removeGeminiAccountFromPanel(button)', context);
  assert.deepEqual(calls, []);
  confirmed = true;
  await vm.runInContext('removeGeminiAccountFromPanel(button)', context);
  assert.deepEqual(calls, [{path: '/api/gemini/accounts/remove', account: 'a', confirmed: true}]);
  assert.equal(feedback.textContent, '已删除');
  assert.equal(target.gemini_removed, true);
  vm.runInContext('renderGeminiAccountOptions(select,state.snapshot.real_accounts.items)', context);
  assert.doesNotMatch(context.select.innerHTML, /a@example/);
  assert.match(context.select.innerHTML, /b@example/);
  assert.equal(context.select.value, 'auto');
});

test('cooldown counts down and becomes awaiting confirmation without changing eligibility', () => {
  const time = {textContent: ''};
  const label = {textContent: ''};
  const status = {textContent: '冷却中', classList: {add(value) { this.added = value; }}};
  const clock = {
    dataset: {cooldownEnd: '20000'},
    querySelector(selector) { return selector === '.account-cooldown-time' ? time : label; },
    closest() { return {querySelector() { return status; }}; },
    setAttribute(_name, value) { this.accessibleLabel = value; },
  };
  let now = 14000;
  const context = vm.createContext({document: {querySelectorAll: () => [clock]}, Date: {now: () => now}});
  load('updateAccountCooldowns', context);
  vm.runInContext('updateAccountCooldowns()', context);
  assert.equal(time.textContent, '0:06');
  assert.equal(status.textContent, '冷却中');
  now = 20000;
  vm.runInContext('updateAccountCooldowns()', context);
  assert.equal(time.textContent, '待核对');
  assert.equal(label.textContent, '已到时间');
  assert.equal(status.textContent, '待核对');
  assert.match(clock.accessibleLabel, /刷新核对/);
});

test('account cards render fallback states without aborting the account list', () => {
  const render = source.slice(source.indexOf('function renderAccounts()'));
  const presentation = render.slice(render.indexOf('    const cooling ='), render.indexOf('    const cooldownSeconds ='));
  for (const status of ['ready', 'blocked', 'unknown', 'checking']) {
    const context = vm.createContext({
      item: {profile:'test', key:'flow-account-test', gemini:'verified'}, state:{snapshot:{}},
      flow:true, signIn:null,
      channelReadFailed:false, officialQuotaData:null, officialQuotaReadFailed:false, flowReadinessObservation:null,
      flowRow:{status,issues:[]}, geminiRow:{status}, issues:[],
      flowWindowIssue: () => null, readinessBadge: row => row.status,
      officialAccount: () => ({paused:false, data:null}),
      geminiAccountAvailability: () => ({manual: status === 'ready', auto: status === 'ready'}),
      geminiCardStatus: () => ({label: status === 'ready' ? '可调用' : '待确认', attention: status !== 'ready'}),
      Date,
    });
    for (const name of ['flowLoginNotice','flowAccountReason']) load(name,context);
    const result = vm.runInContext(presentation + '\n({flowFallback,geminiFallback,flowStatusText,geminiStatusText});', context);
    assert.equal(result.flowStatusText, status);
    assert.equal(Boolean(result.flowFallback), status !== 'ready');
    assert.equal(Boolean(result.geminiFallback), status !== 'ready');
    assert.equal(result.geminiStatusText, status === 'ready' ? '可调用' : '待确认');
  }
});

test('dragging in Gemini keeps the shared order entries omitted by the account tab', async () => {
  const cards = ['b','a'].map(key=>({dataset:{dragKey:key}}));
  const accounts = ['a','hidden','b'].map(key=>({key:'flow-account-'+key}));
  const context = vm.createContext({
    accountDrag:{key:'b'}, accountOrderOverride:null,
    state:{snapshot:{real_accounts:{items:accounts}}},
    applyAccountOrder: items=>items,
    bareAccountKey:key=>key.replace('flow-account-',''),
    document:{querySelectorAll:()=>cards},
    renderAccounts(){},
    postJson:async (path, payload)=>{
      assert.equal(path,'/api/account-order');
      assert.deepEqual(Array.from(payload.order), ['b','hidden','a']);
    },
    refreshChannelStatus(){}
  });
  load('saveAccountOrderFromDom',context);
  vm.runInContext('saveAccountOrderFromDom()',context);
  assert.deepEqual(Array.from(context.accountOrderOverride), ['b','hidden','a']);
});

test('Flow account progress follows the active task and its coordinator stage', () => {
  const context = vm.createContext({});
  load('flowLoginNotice', context);
  load('flowAccountActivity', context);
  load('flowAccountReason', context);
  context.account = {profile:'a'};
  const window = {profile:'a',task_id:'current',state:'preparing'};
  const task = {source_id:'current',source_profile:'a',kind:'image',status:'running'};
  context.snapshot = {flow_coordination:{windows:[window]},tasks:[task]};
  const activity = () => vm.runInContext('flowAccountActivity(account,snapshot)', context);
  assert.equal(activity().taskId, 'current');
  assert.equal(activity().stage, '准备输入');
  const reason = vm.runInContext(
    "flowAccountReason(account,snapshot,{status:'blocked'},'busy',flowAccountActivity(account,snapshot))", context);
  assert.equal(reason, null);
  window.state = 'submitted';
  assert.equal(activity().stage, '生成中');
  window.state = 'downloading';
  assert.equal(activity().stage, '下载中');
  task.status = 'succeeded';
  assert.equal(activity(), null);
  window.state = 'idle';
  context.snapshot.tasks = [{...task, source_id:'next', status:'queued'}];
  assert.equal(activity(), null);
  context.snapshot.tasks[0].status = 'dispatching';
  assert.equal(activity().stage, '派发中');
  context.snapshot.tasks[0].source_profile = 'b';
  assert.equal(activity(), null);
});

test('a manually paused Flow account has its own message, separate from a risk review', () => {
  const context=vm.createContext({});
  load('flowLoginNotice',context);
  load('flowAccountReason',context);
  context.account={profile:'a',flow_operator_paused:true,flow_risk_paused:true,flow_risk_review_required:false};
  const reason=vm.runInContext("flowAccountReason(account,{},{},'ok')",context);
  assert.equal(reason.label,'手动暂停');
  assert.match(reason.text,/账号操作/);
  context.account.flow_risk_review_required=true;
  assert.equal(vm.runInContext("flowAccountReason(account,{}, {},'ok')",context),null);
});

test('pause waits for an older account poll and redraws after unlocking the card', async () => {
  const feedback = {};
  const button = {
    dataset:{flowOperatorPause:'fixture', paused:'true'},
    closest:()=>({querySelector:()=>feedback}),
  };
  const calls = [];
  let endOldPoll;
  const state = {view:'accounts', snapshotFresh:true, snapshot:{real_accounts:{
    items:[{key:'flow-account-fixture', flow_operator_paused:false}],
  }}};
  const inFlight = new Set();
  const context = vm.createContext({
    state, document:{}, accountActionsInFlight:inFlight,
    snapshotRefreshInFlight:new Promise(resolve => { endOldPoll = resolve; }),
    $:()=>({querySelector:()=>feedback}),
    postJson:async (_path, body) => {
      assert.equal(body.paused, true);
      return {ok:true, paused:true, message:'Flow 账号已暂停。'};
    },
    refresh:async () => {
      calls.push('fresh poll');
      state.snapshot.real_accounts.items[0].flow_operator_paused = true;
      assert.equal(inFlight.has(button), true);
    },
    renderAccounts:() => {
      assert.equal(inFlight.size, 0);
      assert.equal(state.snapshot.real_accounts.items[0].flow_operator_paused, true);
      calls.push('render');
    },
  });
  load('setFlowAccountPauseFromPanel', context);
  const pending = context.setFlowAccountPauseFromPanel(button);
  await new Promise(resolve => setImmediate(resolve));
  assert.match(feedback.textContent, /正在同步卡片/);
  assert.deepEqual(calls, []);
  assert.equal(button.disabled, true);
  endOldPoll();
  await pending;
  assert.deepEqual(calls, ['fresh poll', 'render']);
  assert.equal(feedback.textContent, 'Flow 账号已暂停。');
  assert.equal(button.disabled, false);
});

test('the account card shows only the matching failure screenshot', () => {
  const context = vm.createContext({});
  load('flowLoginNotice', context);
  load('flowAccountReason', context);
  load('flowAccountNoticeMarkup', context);
  context.account = {profile:'a'};
  context.snapshot = {flow_coordination:{windows:[{profile:'a',task_id:'stopped',stage:'submitting'}]},
    tasks:[{source_id:'stopped',source_profile:'a',kind:'image',status:'interrupted',
      retry:{state:'needs_review',attempts:[{profile:'a',status:'failed',failure_reason:'等待图片回执超时，结果未确认'}]}}]};
  context.reason = vm.runInContext("flowAccountReason(account,snapshot,{status:'blocked'},'busy')", context);
  assert.equal(context.reason.taskId, 'stopped');
  const markup = vm.runInContext("flowAccountNoticeMarkup(reason,{id:'123456789abc',task_id:'stopped'})", context);
  assert.match(markup, /action="\/api\/flow-warning-screenshots\/123456789abc\/view"/);
  assert.match(markup, /src="\/api\/flow-warning-screenshots\/123456789abc\.png"/);
  assert.match(markup, /<img .*src="\/api\/flow-warning-screenshots\/123456789abc\.png"/);
  assert.doesNotMatch(markup, /失败原因|等待图片回执超时/);
  assert.equal(vm.runInContext("flowAccountNoticeMarkup(reason,null)", context), '');
  assert.equal(vm.runInContext("flowAccountNoticeMarkup(reason,{id:'123456789abc',task_id:'other'})", context), '');
});

test('Flow cooldown shows the failed attempt even after the task succeeds on another account', () => {
  const context = vm.createContext({});
  load('esc', context);
  load('flowLoginNotice', context);
  load('flowAccountReason', context);
  load('flowAccountNoticeMarkup', context);
  context.account = {profile:'a', flow_cooling:true};
  context.snapshot = {
    flow_coordination:{windows:[{profile:'a', state:'idle', task_id:'original'}]},
    tasks:[{source_id:'original', source_profile:'b', kind:'video', status:'succeeded', retry:{
      state:'succeeded', attempts:[
        {id:'original', profile:'a', status:'failed', failure_reason:'PUBLIC_ERROR_UNUSUAL_ACTIVITY'},
        {id:'original', profile:'b', status:'succeeded'}
      ]
    }}]
  };
  context.reason = vm.runInContext("flowAccountReason(account,snapshot,{status:'blocked'},'ok')", context);
  const missing = vm.runInContext('flowAccountNoticeMarkup(reason,null)', context);
  assert.match(missing, /任务 original.*异常活动.*本次未保存截图/);
  const captured = vm.runInContext("flowAccountNoticeMarkup(reason,{id:'123456789abc',task_id:'original'})", context);
  assert.match(captured, /123456789abc\.png/);
  assert.match(captured, /任务 original.*异常活动/);
  assert.doesNotMatch(captured, /本次未保存截图/);
  const unrelated = vm.runInContext("flowAccountNoticeMarkup(reason,{id:'123456789abc',task_id:'other'})", context);
  assert.doesNotMatch(unrelated, /123456789abc\.png/);
});

test('unlinked busy state is rechecked before reporting a persistent problem', () => {
  const context = vm.createContext({});
  load('flowLoginNotice', context);
  load('flowAccountReason', context);
  const reason = vm.runInContext("flowAccountReason({profile:'a'},{tasks:[]},{status:'blocked'},'busy')", context);
  assert.equal(reason.label, '正在复查');
  const after = vm.runInContext("flowAccountReason({profile:'a'},{tasks:[]},{busyRechecked:true},'busy')", context);
  assert.equal(after.label, '暂不可用原因');
  assert.match(after.text, /复查后仍无法确认/);
  const stale = vm.runInContext("flowAccountReason({profile:'a'},{tasks:[]},{activeTask:'old'},'busy')", context);
  assert.equal(stale.label, '正在复查');
});

test('idle Flow drafts are preserved until manual confirmation', () => {
  const context = vm.createContext({});
  load('flowLoginNotice', context);
  load('flowAccountReason', context);
  const reasonFor = (row) => vm.runInContext(
    `flowAccountReason({profile:'a'},{tasks:[]},${JSON.stringify(row)},'draft')`, context);
  assert.equal(reasonFor({recovering:true}).label, '自动恢复中');
  assert.match(reasonFor({status:'blocked'}).text, /已保留草稿和附件/);
  assert.match(reasonFor({status:'blocked',draftResetAttempted:true}).text, /刷新后仍有/);
});

test('a running account is queued rather than marked failed, while real blockers remain', () => {
  const account = {profile:'a'};
  const context = vm.createContext({
    flowReadinessObservation:{pageChecks:{accounts:{a:'busy'}}},
    flowWindowIssue:()=>null, flowRecoveryLabels:{},
    flowGovernance:()=>({shared:[],rows:[{account,issues:[]}]}),
  });
  load('flowLoginNotice', context);
  load('accountIssues', context);
  load('auditFlowAccounts', context);
  context.account = account;
  context.snapshot = {real_accounts:{items:[account]},tasks:[{kind:'image',source_profile:'a',status:'running'}],
    flow_coordination:{windows:[{profile:'a',state:'submitted'}]}};
  assert.equal(vm.runInContext('accountIssues(account,snapshot).length',context),0);
  const rows=vm.runInContext("auditFlowAccounts(snapshot,{available:true,active:1,maximum:3},{accounts:{a:'busy'}},0)",context);
  assert.equal(rows[0].status,'queue');
  context.snapshot.tasks=[];
  const fresh=vm.runInContext("auditFlowAccounts(snapshot,{available:true,active:1,maximum:3},{accounts:{a:'busy'},active_tasks:{a:'live'}},0)",context);
  assert.equal(fresh[0].status,'queue');
  context.flowGovernance=()=>({shared:[],rows:[{account,issues:[{title:'Google 要求验证'}]}]});
  assert.equal(vm.runInContext("auditFlowAccounts(snapshot,{available:true},{accounts:{a:'busy'}},0)[0].status",context),'blocked');
});

test('Flow shows the project match and early delivery in task history', () => {
  const context=vm.createContext({esc:String});
  load('taskFailureMarkup',context);
  context.item={status:'succeeded',self_recovery:[{action:'original_image_result_matched'},
    {action:'original_image_early_delivery'}]};
  const text=vm.runInContext('taskFailureMarkup(item)',context);
  assert.match(text,/已核对原项目的图片/);
  assert.match(text,/提前找回图片/);
  assert.doesNotMatch(text,/失败原因/);
});

test('Flow distinguishes results awaiting review from exhausted retry failures', () => {
  const context=vm.createContext({statusBadge:value=>value});
  load('flowTaskStatusBadge',context);
  context.item={kind:'image',status:'interrupted',retry:{state:'needs_review',attempts:[{
    failure_reason:'no image reply within 240 s, and no new image is in the project'}]}};
  assert.equal(vm.runInContext('flowTaskStatusBadge(item)',context),'review');
  context.item.status='running';context.item.lookup_pending=true;
  assert.equal(vm.runInContext('flowTaskStatusBadge(item)',context),'running');
  context.item.status='interrupted';
  assert.equal(vm.runInContext('flowTaskStatusBadge(item)',context),'review');
  delete context.item.lookup_pending;
  context.item.status='queued';context.item.retry.state='pending_switch';
  assert.equal(vm.runInContext('flowTaskStatusBadge(item)',context),'waiting_retry');
  context.item.status='running';context.item.retry.state='active';
  assert.equal(vm.runInContext('flowTaskStatusBadge(item)',context),'running');
  context.item.status='failed';context.item.retry.state='exhausted';
  context.item.retry.attempts=[1,2,3].map(ordinal=>({ordinal,status:'failed',finished:1}));
  assert.equal(vm.runInContext('flowTaskStatusBadge(item)',context),'failed');
});


test('ready account clears historical failure but preserves task history and current blockers', () => {
  const context=vm.createContext({});
  load('flowLoginNotice', context);
  load('flowAccountReason',context);
  context.account={profile:'a'};
  context.snapshot={flow_coordination:{windows:[{profile:'a',task_id:'old'}]},tasks:[{
    kind:'image',source_profile:'a',source_id:'old',status:'failed',failure_reason:'Google 提示异常活动'}]};
  const original=JSON.stringify(context.snapshot);
  assert.equal(vm.runInContext("flowAccountReason(account,snapshot,{status:'ready',issues:[]},'ready')",context),null);
  assert.equal(JSON.stringify(context.snapshot),original);
  assert.equal(vm.runInContext("flowAccountReason(account,snapshot,{status:'blocked',issues:[{title:'风控暂停'}]},'ready').taskId",context),'old');
});
