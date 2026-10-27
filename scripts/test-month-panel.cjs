// Exercise the actual month controller, without a browser, real bills or API key.
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const source=fs.readFileSync(path.join(__dirname,'../ledgerlens/static/month.js'),'utf8');
const notes=new Map(), storage=new Map();
let failSave=false, releaseSave=null, holdSave=false;
function create(){
  const nodes={};
  const node=id=>nodes[id]??=( {value:'',textContent:'',disabled:false,hidden:false} );
  const context=vm.createContext({
    document:{getElementById:node}, setTimeout:()=>1,clearTimeout:()=>{},confirm:()=>true,
    localStorage:{getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v),removeItem:k=>storage.delete(k)},
    api:async(url,body)=>{
      if(body){
        if(failSave)throw Error('synthetic save failure');
        if(holdSave){holdSave=false;await new Promise(resolve=>releaseSave=resolve);}
        const old=notes.get(body.month);
        if(body.revision!==(old?.revision||0))throw Error('其他窗口已更新');
        const value={...body,revision:body.revision+1};notes.set(body.month,value);return value;
      }
      const month=new URL(url,'http://localhost').searchParams.get('month');
      return {note:notes.get(month)||{month,text:'',revision:0},totals:{income:50000,expense:7500,net:42500}};
    }
  });
  vm.runInContext(source,context);
  const panel=vm.runInContext('MonthPanel',context);
  panel.bind(next=>panel.load(next));
  return {panel,node};
}
(async()=>{
  let {panel,node}=create();
  await panel.load('2026-10');
  assert.equal(node('monthIncome').textContent,'¥ 500.00');
  assert.equal(node('monthNet').textContent,'¥ 425.00');
  node('monthNote').value='十月旅行 <script>文字</script>';node('monthNote').oninput();
  await panel.load('2026-09'); // saves October before switching
  assert.equal(notes.get('2026-10').text,'十月旅行 <script>文字</script>');
  assert.equal(node('monthNote').value,'');
  node('monthNote').value='九月';await panel.flush();
  await panel.load('2026-10');
  assert.equal(node('monthNote').value,'十月旅行 <script>文字</script>');
  assert.match(panel.route(),/minTime=1790784000&maxTime=1793462399$/);
  await panel.load('2026-12');await node('monthNext').onclick();
  assert.equal(panel.current(),'2027-01');
  await node('monthPrev').onclick();assert.equal(panel.current(),'2026-12');
  await node('monthToday').onclick();assert.equal(panel.current(),panel.today);

  await panel.load('2026-10');
  node('monthNote').value='first';holdSave=true;const pending=panel.flush();
  node('monthNote').value='edited during save';releaseSave();await pending;
  assert.equal(notes.get('2026-10').text,'edited during save');

  node('monthNote').value='unsaved';node('monthNote').oninput();failSave=true;
  await assert.rejects(()=>panel.load('2026-09'),/synthetic save failure/);
  assert.equal(panel.current(),'2026-10');assert.equal(node('monthNote').value,'unsaved');
  failSave=false;
  ({panel,node}=create());await panel.load('2026-10'); // recover draft after reload
  assert.equal(node('monthNote').value,'unsaved');await panel.flush();
  assert.equal(notes.get('2026-10').text,'unsaved');
  assert.equal(storage.has('ll_month_draft:2026-10'),false);

  node('monthNote').value='stale local draft';node('monthNote').oninput();
  notes.set('2026-10',{month:'2026-10',text:'other window',revision:99});
  ({panel,node}=create());await panel.load('2026-10');
  assert.equal(node('monthNote').value,'stale local draft');
  await assert.rejects(()=>panel.load('2026-09'),/其他窗口/);
  assert.equal(notes.get('2026-10').text,'other window');
  await assert.rejects(()=>panel.load('2026-13'),/有效月份/);
  console.log('Month panel PASS: totals, month/year switching, save-before-switch, drafts, concurrent typing and stale-window protection.');
})().catch(error=>{console.error(error);process.exitCode=1;});
