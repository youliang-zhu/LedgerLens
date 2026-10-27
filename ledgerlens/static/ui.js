'use strict';
const $=id=>document.getElementById(id);
const kinds={expense:'支出',income:'收入',refund:'购物退款',transfer:'自有账户转账',excluded:'不计收支',duplicate:'重复记录'};
const platformNames={wechat:'微信',alipay:'支付宝',cmb:'招商银行'};
const states={pending:'待审核',deferred:'已暂缓',approved:'已确认待入账',posted:'已入账',resolved:'已确认不计收支',sending:'正在入账',uncertain:'写入结果待核对'};
const money=n=>(n/100).toFixed(2);
let state, selected, busy=false;
let dashboardRoute='#/', dashboardRevision=0;
function el(tag,text,cls){const x=document.createElement(tag);if(text!==undefined)x.textContent=text;if(cls)x.className=cls;return x;}
async function api(path,body){const r=await fetch(path,body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json','X-LedgerLens':'1'},body:JSON.stringify(body)});const v=await r.json();if(!r.ok)throw Error(v.error||'操作未完成');return v;}
async function guarded(fn){if(busy)return;busy=true;try{await fn();}catch(e){alert(e.message);}finally{busy=false;}}
async function refresh(keep=false){state=await api('/ll/state');$('notice').textContent=(state.incomplete?`统计尚不完整：${state.pending-(state.awaiting_ai||0)} 笔需人工／暂缓，${state.awaiting_ai||0} 笔待 AI 检查，${state.unsynced} 笔已确认待写入或需核对；${state.posted} 笔已入账。`:`当前上传记录已处理，${state.posted} 笔计入收支看板。`)+` 自动确认 ${state.auto_approved||0} 笔；已屏蔽 ${state.suppressed||0} 笔小于 1 元的流水（原始记录保留）。`;renderJob();$('count').textContent=`需人工 ${state.pending-(state.awaiting_ai||0)} 笔 · 待 AI ${state.awaiting_ai||0} 笔`;$('publish').disabled=state.job.state==='running'||!state.items.some(i=>i.state==='approved');renderList();renderBatches();if(!keep)renderDetail();}
function renderJob(){const running=state.job.state==='running';$('job').textContent=(state.job.message||(state.combined_review?'联合结果已保存：明确记录已自动确认，剩余记录显示具体缺失信息；点击“入账已确认记录”更新看板。':''))+(running?` 已等待 ${state.job.elapsed_seconds||0} 秒，本批最多再等待 ${state.job.remaining_seconds||0} 秒。检查期间暂停确认和入账，结束后自动恢复。`:'');$('cancelAI').hidden=!running;$('autoReview').disabled=running;$('autoReview').textContent=running?'AI 联合检查中…':'联合处理全部账单';$('upload').disabled=running;}
function awaitingAI(i){return i.state==='pending'&&i.approval_source!=='human'&&i.review_policy!=='combined-review-v2';}
function visible(){const term=$('search').value.toLowerCase(),filter=$('filter').value;return state.items.filter(i=>(filter==='all'||(filter==='pending'?i.state==='pending'&&!awaitingAI(i):filter==='awaiting_ai'?awaitingAI(i):filter==='unhandled'?['pending','deferred'].includes(i.state):i.state===filter)||(filter==='automatic'&&i.approval_source==='ai'&&['approved','posted','resolved'].includes(i.state)))&&(JSON.stringify(i.raw).toLowerCase().includes(term)||i.id.toLowerCase().includes(term)||money(i.raw.amount_cents).includes(term)));}
function renderList(){const rows=visible();$('list').replaceChildren();if(!rows.some(x=>x.id===selected))selected=rows[0]?.id;if(!rows.length)$('list').append(el('p','没有符合条件的记录。','empty'));for(const i of rows){const b=el('button');b.className=i.id===selected?'active':'';const line=el('div',undefined,'line');line.append(el('span',i.raw.counterparty||i.raw.type,'name'),el('strong','¥'+money(i.raw.amount_cents)));b.append(line,el('p',i.raw.datetime+' · '+states[i.state],'small'));b.onclick=()=>{selected=i.id;renderList();renderDetail();};$('list').append(b);}}
function renderBatches(){$('batches').replaceChildren();$('batches').append(el('p',`已导入 ${state.batches.length} 批原始账单，按全部来源联合核对；自动确认 ${state.auto_approved||0} 笔。银行重复项保留原件，仅不重复统计。`));if(state.awaiting_ai)$('batches').append(el('p',`${state.awaiting_ai} 笔尚未完成新版 AI 检查，不等于有疑点。点击上方“联合处理全部账单”。`));}
function field(label,node,wide=false){const l=el('label',label,wide?'wide':'');l.append(node);return l;}
function reviewEvidence(panel,item){if(item.approval_source)panel.append(el('p','确认来源：'+(item.approval_source==='ai'?'AI + 本地规则':'人工')));if(item.review_reason)panel.append(el('div',item.review_reason,'hint'));}
function renderDetail(){const panel=$('detail');panel.replaceChildren();const i=state.items.find(x=>x.id===selected);if(!i){panel.append(el('p','没有待处理记录。'));return;}const r=i.raw;panel.append(el('h2',r.counterparty||r.type));const facts=el('dl',undefined,'facts');for(const [k,v]of[['金额','¥'+money(r.amount_cents)],['时间',r.time_precision==='date'?r.datetime.slice(0,10)+'（仅记账日期）':r.datetime],['来源',`${platformNames[r.platform]||r.platform} · ${r.source_page?'第 '+r.source_page+' 页 · 页内第 '+r.raw['页内行号']+' 笔':'原表第 '+r.source_row+' 行'}`],['原始类型',r.type+' / '+r.direction],['状态',r.status],['商品',r.description],['支付方式',r.method],['来源编号',i.id]]){facts.append(el('dt',k),el('dd',v));}panel.append(facts);for(const h of i.hints.filter(h=>!h.startsWith('首次接入逐笔确认')))panel.append(el('div',h,'hint'));if(i.state==='uncertain')panel.append(el('p','写入可能已成功。已停止自动重试，请先核对账本，防止重复。','hint'));
reviewEvidence(panel,i);const form=el('div',undefined,'form'),kind=el('select'),category=el('input'),target=el('select'),note=el('textarea');kind.id='kind';kind.setAttribute('aria-label','记账类型');for(const [value,label]of Object.entries(kinds)){const o=el('option',label);o.value=value;kind.append(o);}kind.value=i.kind;category.value=i.category;category.setAttribute('aria-label','分类');note.value=i.note;note.rows=2;note.setAttribute('aria-label','审核说明');target.setAttribute('aria-label','关联记录');const catLabel=field('分类',category),targetLabel=field('关联原消费／保留记录',target,true);form.append(field('记账类型',kind),catLabel,targetLabel,field('说明（转账、不计收支、重复时必填）',note,true));
function adjust(){catLabel.hidden=!['expense','income'].includes(kind.value);targetLabel.hidden=!['refund','duplicate'].includes(kind.value);target.replaceChildren();const empty=el('option','请选择已确认的原记录');empty.value='';target.append(empty);for(const other of state.items){if(other.id===i.id||!['approved','posted','resolved'].includes(other.state))continue;if(kind.value==='refund'&&other.kind!=='expense')continue;if(kind.value==='duplicate'&&((!['expense','income','transfer'].includes(other.kind)&&!(r.platform==='cmb'&&r.direction==='收入'&&other.kind==='refund'))||other.raw.amount_cents!==r.amount_cents))continue;const option=el('option',`${other.raw.datetime} · ${other.raw.counterparty} · ¥${money(other.raw.amount_cents)} · ${other.id}`);option.value=other.id;target.append(option);}target.value=i.target;}kind.onchange=adjust;adjust();panel.append(form);
const buttons=el('div',undefined,'buttons');for(const [action,title,cls]of[['confirm','确认，下一笔','primary'],['edit','保存修改',''],['defer','暂缓','']]){const btn=el('button',title,cls);btn.disabled=state.job.state==='running'||['posted','resolved','sending','uncertain'].includes(i.state);btn.onclick=()=>guarded(async()=>{await api('/ll/decision',{id:i.id,action,kind:kind.value,category:category.value,target:['refund','duplicate'].includes(kind.value)?target.value:'',note:note.value});await refresh();});buttons.append(btn);}panel.append(buttons);const details=el('details');details.append(el('summary','查看原始字段'),el('pre',JSON.stringify(r.raw,null,2)));panel.append(details);}
$('filter').onchange=$('search').oninput=()=>{renderList();renderDetail();};
$('upload').onclick=()=>guarded(async()=>{const files=[];for(const platform of ['wechat','alipay','cmb']){const f=$(platform).files[0];if(!f)continue;if(f.size>15*1024*1024)throw Error('单个文件不能超过 15 MB');const content=await new Promise((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(reader.result.split(',')[1]);reader.onerror=reject;reader.readAsDataURL(f);});files.push({platform,name:f.name,content});}if(!files.length)throw Error('请先选择账单');const result=await api('/ll/upload',{files,ai:$('ai').checked});$('wechat').value=$('alipay').value=$('cmb').value='';await refresh();alert(`新增 ${result.added} 笔，已存在 ${result.skipped} 笔。`);});
$('publish').onclick=()=>guarded(async()=>{let result;try{result=await api('/ll/publish',{});}finally{invalidateDashboard();}await refresh();alert(`本次写入收支账本 ${result.posted_now} 笔。`);});
$('autoReview').onclick=()=>guarded(async()=>{if(confirm('将联合所有已导入平台核对待处理账单，可能分组调用 API 并产生费用。明确消费、收入、退款及重复来源自动确认，其余留给人工。继续？')){await api('/ll/ai',{});await refresh();}});
$('cancelAI').onclick=()=>guarded(async()=>{if(confirm('取消后恢复人工审核，迟到的 AI 结果不会采用；已完成批次的确认保留。服务商可能仍处理已发送请求并计费。继续？')){await api('/ll/ai/cancel',{job_id:state.job.id});await refresh();}});
function showTab(id){for(const tab of ['review','dashboard','archives'])$(tab).hidden=tab!==id;}
function invalidateDashboard(){
    const old=$('ezframe');
    try{const route=old.contentWindow?.location.hash;if(route?.startsWith('#/'))dashboardRoute=route;}catch{/* A frame still loading may not expose its location. */}
    // Merely assigning /desktop#... can be a same-document hash navigation:
    // ezBookkeeping then retains old Pinia accounts/categories/overview/calendar.
    // Replace the browsing context, not the user's settings or ledger records.
    const frame=el('iframe');frame.id='ezframe';frame.title='ezBookkeeping 统计看板';
    old.replaceWith(frame);
    return frame;
}
async function openDashboard(monthChanged=false){
    const frame=invalidateDashboard();
    $('dashboardRefresh').disabled=true;
    $('dashboardStatus').textContent='正在重新加载看板…';
    try{
        if(!monthChanged)await MonthPanel.load();
        if(monthChanged||MonthPanel.current()!==MonthPanel.today)dashboardRoute=MonthPanel.route();
        await refresh(true);
        const session=await api('/ll/ez-session');
        localStorage.setItem('ebk_user_token',session.token);
        localStorage.setItem('ebk_user_info',JSON.stringify(session.user));
        showTab('dashboard');
        frame.src=`/desktop?ll_view=${Date.now()}-${++dashboardRevision}${dashboardRoute}`;
        $('dashboardStatus').textContent='每次进入均重新读取已入账数据；流水账户余额不代表真实资产。';
    }catch(error){
        $('dashboardStatus').textContent='看板加载失败，旧数据显示已清除。请点击“刷新看板”重试。';
        throw error;
    }finally{$('dashboardRefresh').disabled=false;}
}
async function renderArchives(){
    const data=await api('/ll/archives');
    $('archiveRoot').textContent='保存位置：'+data.root;
    $('archiveList').replaceChildren();
    if(!data.archives.length)$('archiveList').append(el('p','还没有保存的账单，请先在“账单与审核”中上传。'));
    const statuses={imported:'已导入',failed:'导入失败，原件保留',unfinished:'未完成导入／历史存档',damaged:'存档清单异常，请检查目录'};
    const integrity={ok:'原件校验通过',changed:'警告：原件已被修改',missing:'警告：原件缺失',unverified:'原件存在，无历史校验值'};
    for(const a of data.archives){
        const card=el('article',undefined,'archive-card');
        card.append(el('h2',statuses[a.status]));
        const date=a.saved_at?new Date(a.saved_at).toLocaleString():'未知';
        card.append(el('p',`${a.time_estimated?'目录时间（历史上传时间未知）':'上传时间'}：${date}`,'small'));
        if(a.added!==null&&a.added!==undefined)card.append(el('p',`新增 ${a.added} 笔，跳过已存在 ${a.skipped} 笔。`,'small'));
        for(const f of a.files){
            const file=el('div',undefined,'archive-file');
            file.append(el('strong',f.name));
            file.append(el('p',`${platformNames[f.platform]||'未知来源'} · ${f.count===null?'未解析':f.count+' 笔原始流水'}${f.start?' · '+f.start+' 至 '+f.end:''} · ${integrity[f.integrity]}`));
            file.append(el('p',f.path,'small'));
            card.append(file);
        }
        const open=el('button','打开所在文件夹');
        open.onclick=()=>guarded(()=>api('/ll/archive/open',{id:a.id}));
        card.append(open);$('archiveList').append(card);
    }
}
$('reviewTab').onclick=()=>{showTab('review');refresh().catch(e=>alert(e.message));};
$('archiveTab').onclick=()=>guarded(async()=>{showTab('archives');await renderArchives();});
$('archiveRefresh').onclick=()=>guarded(renderArchives);
$('dashboardTab').onclick=$('dashboardRefresh').onclick=()=>guarded(()=>openDashboard());
MonthPanel.bind(next=>guarded(async()=>{try{await MonthPanel.load(next);await openDashboard(true);}catch(e){MonthPanel.error(e);$('monthPicker').value=MonthPanel.current();throw e;}}));
(async()=>{try{const key=new URLSearchParams(location.hash.slice(1)).get('key');if(key){await api('/ll/session',{key});history.replaceState(null,'','/');}await refresh();setInterval(()=>{if(state?.job.state==='running'&&!busy)refresh(true).then(()=>{if(state.job.state!=='running')renderDetail();}).catch(()=>{$('job').textContent='暂时无法获取检查状态，正在重连；请勿重复提交。若持续无响应，请关闭并重新打开 LedgerLens，已保存数据会保留。';});},3000);}catch(e){$('notice').textContent=e.message;}})();
