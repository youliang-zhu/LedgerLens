'use strict';
// Personal notes are independent from bill evidence and never sent to the AI API.
const MonthPanel=(()=>{
    const parts=new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit'}).formatToParts(new Date());
    const today=parts.find(p=>p.type==='year').value+'-'+parts.find(p=>p.type==='month').value;
    let month=today, revision=0, saved='', loaded=false, saving=null, timer=null, conflict=false;
    const get=id=>document.getElementById(id);
    const key=()=>`ll_month_draft:${month}`;
    const valid=value=>/^(19\d{2}|20\d{2}|2100)-(0[1-9]|1[0-2])$/.test(value);
    function controls(disabled){for(const id of ['monthPrev','monthNext','monthToday','monthPicker','monthRetry','monthReload'])get(id).disabled=disabled;get('monthNote').disabled=disabled||!loaded;}
    function error(e){get('monthSaveStatus').textContent='未保存：'+e.message;get('monthRetry').hidden=false;get('monthReload').hidden=false;}
    function draft(){try{if(get('monthNote').value===saved)localStorage.removeItem(key());else localStorage.setItem(key(),JSON.stringify({text:get('monthNote').value,revision}));}catch{/* Server save still works when browser storage is unavailable. */}}
    async function flush(){
        clearTimeout(timer);
        if(!loaded)return;
        if(conflict)throw Error('其他窗口已更新本月总结，请先复制草稿再重新读取');
        if(saving){await saving;return flush();}
        const text=get('monthNote').value;
        if(text===saved)return;
        get('monthSaveStatus').textContent='正在保存…';
        saving=api('/ll/month-note',{month,text,revision}).then(result=>{
            revision=result.revision;saved=text;draft();
            get('monthSaveStatus').textContent='已保存到本机';
            get('monthRetry').hidden=get('monthReload').hidden=true;
        }).finally(()=>{saving=null;});
        await saving;
        if(get('monthNote').value!==saved)return flush();
    }
    async function load(next=month){
        if(!valid(next))throw Error('请选择 1900–2100 年的有效月份');
        await flush();
        controls(true);
        try{
            const data=await api('/ll/month?month='+encodeURIComponent(next));
            if(data.note.month!==next)throw Error('月份响应不匹配');
            month=next;revision=data.note.revision;saved=data.note.text;loaded=true;conflict=false;
            get('monthPicker').value=month;
            get('monthTitle').textContent=month.replace('-', ' 年 ')+' 月';
            get('monthNoteLabel').textContent=month+' 本月总结';
            get('monthNote').value=saved;
            get('monthSaveStatus').textContent=saved?'已保存到本机':'写下本月回顾，自动保存';
            get('monthRetry').hidden=get('monthReload').hidden=true;
            try{
                const stored=JSON.parse(localStorage.getItem(key())||'null');
                if(stored&&typeof stored.text==='string'&&stored.text!==saved){
                    get('monthNote').value=stored.text;conflict=stored.revision!==revision;
                    get('monthSaveStatus').textContent=conflict?'草稿与已保存版本不同，请复制后重新读取':'已恢复未保存草稿';
                    get('monthRetry').hidden=false;get('monthReload').hidden=!conflict;
                }else{localStorage.removeItem(key());}
            }catch{/* A malformed local draft cannot overwrite the saved note. */}
            const totals=data.totals;
            for(const [id,field] of [['monthIncome','income'],['monthExpense','expense'],['monthNet','net']])get(id).textContent=totals?'¥ '+(totals[field]/100).toFixed(2):'暂不可用';
            get('monthTotalsStatus').textContent=data.totals_error||'仅统计所选月份已入账记录；支出已扣除已入账退款。';
        }finally{controls(false);get('monthPicker').value=month;}
    }
    function shifted(delta){const [year,number]=month.split('-').map(Number);const date=new Date(Date.UTC(year,number-1+delta,1));return date.getUTCFullYear()+'-'+String(date.getUTCMonth()+1).padStart(2,'0');}
    function route(){const [year,number]=month.split('-').map(Number);const start=Date.UTC(year,number-1,1)/1000-8*3600;const end=Date.UTC(year,number,1)/1000-8*3600-1;return `#/transaction/list?pageType=1&dateType=255&minTime=${start}&maxTime=${end}`;}
    function bind(change){
        get('monthPicker').value=month;
        get('monthNote').disabled=true;
        get('monthPrev').onclick=()=>change(shifted(-1));
        get('monthNext').onclick=()=>change(shifted(1));
        get('monthToday').onclick=()=>change(today);
        get('monthPicker').onchange=()=>change(get('monthPicker').value);
        get('monthNote').oninput=()=>{draft();get('monthSaveStatus').textContent='未保存…';clearTimeout(timer);timer=setTimeout(()=>flush().catch(error),600);};
        get('monthNote').onblur=()=>flush().catch(error);
        get('monthRetry').onclick=()=>flush().catch(error);
        get('monthReload').onclick=()=>{if(confirm('放弃未保存的草稿，重新读取本机已保存的总结？')){localStorage.removeItem(key());get('monthNote').value=saved;conflict=false;load().catch(error);}};
    }
    return {load,flush,bind,route,error,current:()=>month,today};
})();
