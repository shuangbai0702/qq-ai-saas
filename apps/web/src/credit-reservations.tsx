import {useRef,useState} from 'react';
import {api} from './api';
import {useLifetime,useLiveResource} from './hooks';
import './credit-reservations.css';

const labels={unknown:'用量待核实',receipt:'回执待结算',dispatched:'等待回执',reserved:'尚未派发'};
const reasons:Record<string,string>={
 usage_missing:'上游未返回完整用量',transport_unconfirmed:'请求结果未确认',upstream_rejected:'上游拒绝了本次派发',
};
type State=keyof typeof labels;
type Reservation={
 canWaive:boolean;
 id:string;bot_id:string;bot_name:string|null;qq_uin:string|null;tenant_id:string;
 tokens:number;campaign_tokens:number;created_at:string;dispatch_state:State;diagnostic_code:string|null;
 provider_id:string|null;provider_name:string|null;dispatched_at:string|null;usage_tokens:number|null;
};
type Report={
 asOf:string;page:number;pageSize:number;total:number;tokens:string;
 summary:{dispatch_state:State;count:number;tokens:string;oldest:string}[];items:Reservation[];
};
const initial={q:'',hours:'0',reason:'',state:'',page:'1'};
const date=(value:string)=>new Date(value).toLocaleString('zh-CN',{hour12:false});
const tokens=(value:number|string)=>BigInt(value).toLocaleString('zh-CN')+' Token';
function elapsed(start:string,asOf:string){
 const minutes=Math.max(0,Math.floor((Date.parse(asOf)-Date.parse(start))/60000));
 if(minutes<1)return '不足 1 分钟';
 if(minutes<60)return minutes+' 分钟';
 const hours=Math.floor(minutes/60);
 return hours<24?hours+' 小时 '+minutes%60+' 分钟':Math.floor(hours/24)+' 天 '+hours%24+' 小时';
}

export function CreditReservations(){
 const [text,setText]=useState(''),[filters,setFilters]=useState(initial);
 const {data,error,refresh}=useLiveResource<Report>('/admin/platform-model-reservations?'+new URLSearchParams(filters),0);
 const owner=useLifetime(),pending=useRef(false);
 const [busy,setBusy]=useState(false),[result,setResult]=useState(''),[failure,setFailure]=useState('');
 const receipts=data?.summary.find(s=>s.dispatch_state==='receipt')?.count??0;
 const pages=data?Math.max(1,Math.ceil(data.total/data.pageSize)):1;
 function select(patch:Partial<typeof filters>){
  const next={...filters,page:'1',...patch};
  if((Object.keys(next) as (keyof typeof filters)[]).every(key=>next[key]===filters[key]))void refresh();
  else setFilters(next);
 }
 async function reconcile(){
  const page=owner.current;if(!page||page.signal.aborted||pending.current)return;
  pending.current=true;setBusy(true);setResult('');setFailure('');
  try{const r=await api('/admin/platform-model-reservations/reconcile',{},'POST',page.signal);if(!page.signal.aborted){setResult(`已结算 ${r.settled} 笔真实回执。`);await refresh()}}
  catch(e){if(!page.signal.aborted)setFailure((e as Error).message)}finally{pending.current=false;if(!page.signal.aborted)setBusy(false)}
 }
 async function waive(row:Reservation){
  const page=owner.current;if(!page||page.signal.aborted||pending.current)return;
  if(!window.confirm(`由平台承担 ${row.bot_name||row.bot_id} 的历史消耗（预留编号 ${row.id}），解除 ${Number(row.tokens).toLocaleString()} Token 预留？原始 unknown 证据会保留，过期活动额度不会复活。`))return;
  pending.current=true;setBusy(true);setResult('');setFailure('');
  try{const r=await api('/admin/platform-model-reservations/'+encodeURIComponent(row.id)+'/waive',{expectedTokens:Number(row.tokens),expectedCreatedAt:new Date(row.created_at).toISOString(),reason:'管理员明确决定由平台承担无法核实的历史成本'},'POST',page.signal);if(!page.signal.aborted){setResult(r.released?'已解除历史预留并保存承担决定。':'该笔已处理，未重复解除。');await refresh()}}
  catch(e){if(!page.signal.aborted)setFailure((e as Error).message)}finally{pending.current=false;if(!page.signal.aborted)setBusy(false)}
 }
 return <div className="credit-review">
  <div className="credit-heading">
   <div><h2>全平台预留</h2><small>{data&&'截至 '+date(data.asOf)}</small></div>
   <div className="button-row">
    <button className="secondary" disabled={busy} onClick={()=>void refresh()}>刷新预留</button>
    <button className="secondary" disabled={busy||!receipts||!!error} onClick={()=>void reconcile()}>结算全平台已有回执</button>
   </div>
  </div>
  <p className="muted">结算只处理已保存用量的回执。用量不明时保留预扣，不会按时长自动退款或重发请求。</p>
  {error&&<p role="alert">查询失败 · {error}</p>}
  {failure&&<p role="alert">{failure}</p>}
  {result&&<p role="status">{result}</p>}
  <div className="credit-states" role="group" aria-label="按预留状态筛选">
   {(Object.keys(labels) as State[]).map(state=>{
    const row=data?.summary.find(s=>s.dispatch_state===state);
    return <button className="secondary" key={state} disabled={busy} aria-pressed={filters.state===state}
     onClick={()=>select({state:filters.state===state?'':state})}>
     <span>{labels[state]} · {data?(row?.count??0)+' 笔':'—'}</span>
     <strong>{data?tokens(row?.tokens??0):'—'}</strong>
     <small>{row&&data?'最久 '+elapsed(row.oldest,data.asOf):' '}</small>
    </button>;
   })}
  </div>
  <form className="credit-search" onSubmit={e=>{e.preventDefault();select({q:text.trim()})}}>
   <label className="field"><span>查找预留</span>
    <input placeholder="QQ、机器人、供应商或编号" disabled={busy} maxLength={100} value={text} onChange={e=>setText(e.target.value)}/>
   </label>
   <label className="field"><span>预留时长</span><select disabled={busy} value={filters.hours} onChange={e=>select({hours:e.target.value})}>
    <option value="0">不限时长</option><option value="1">至少 1 小时</option><option value="24">至少 24 小时</option><option value="168">至少 7 天</option>
   </select></label>
   <label className="field"><span>原因</span><select disabled={busy} value={filters.reason} onChange={e=>select({reason:e.target.value})}>
    <option value="">全部原因</option>{Object.entries(reasons).map(([key,value])=><option key={key} value={key}>{value}</option>)}
   </select></label>
   <div className="button-row"><button className="secondary" disabled={busy}>搜索</button>
    <button type="button" className="secondary" disabled={busy} onClick={()=>{setText('');select(initial)}}>重置</button></div>
  </form>
  {!error&&!data&&<p role="status">正在查询预留…</p>}
  {data&&!error&&<>
   <p role="status">{filters.state?labels[filters.state as State]:'全部状态'}{filters.q&&' · “'+filters.q+'”'} · 共 {data.total} 笔，预留 {tokens(data.tokens)}。按预留时间从早到晚排列。</p>
   {!data.total&&<p className="muted">没有符合条件的预留。</p>}
   {data.items.map(row=>{
    return <article className="credit-entry" key={row.id}>
     <div><strong>{row.bot_name||'机器人'}</strong><small>{row.qq_uin?'当前 QQ '+row.qq_uin:'暂无 QQ 绑定'}</small></div>
     <div><strong>{labels[row.dispatch_state]}</strong>
      <small>{row.diagnostic_code?reasons[row.diagnostic_code]||row.diagnostic_code:row.canWaive?'历史记录缺少派发信息':null}</small>
     </div>
     <div><strong>预留 {tokens(row.tokens)}</strong>
      <small>{row.usage_tokens!==null?'回执 '+tokens(row.usage_tokens):'已等 '+elapsed(row.created_at,data.asOf)}</small></div>
     <div><time dateTime={row.created_at}>{date(row.created_at)}</time><small>{row.provider_name?'当前供应商名称 '+row.provider_name:row.provider_id||'未记录供应商'}</small></div>
     <details><summary>核对详情</summary>
      <div>预留编号 {row.id}</div><div>机器人编号 {row.bot_id}</div><div>租户编号 {row.tenant_id}</div>
      <div>供应商编号 {row.provider_id||'未记录'} · 派发时间 {row.dispatched_at?date(row.dispatched_at):'未记录'}</div>
      <div>其中活动额度 {tokens(row.campaign_tokens)}{row.diagnostic_code&&' · 诊断码 '+row.diagnostic_code}</div>
      {row.canWaive&&<button className="secondary" disabled={busy} onClick={()=>void waive(row)}>平台承担并解除</button>}
     </details>
    </article>;
   })}
   {pages>1&&<div className="button-row">
    <button className="secondary" disabled={busy||data.page<=1} onClick={()=>select({page:String(data.page-1)})}>上一页</button>
    <span>第 {data.page} / {pages} 页</span>
    <button className="secondary" disabled={busy||data.page>=pages} onClick={()=>select({page:String(data.page+1)})}>下一页</button>
   </div>}
  </>}
 </div>;
}
