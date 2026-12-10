import type {BotConfig} from '../../../packages/contracts/index';
import {behaviorDefaults} from '../../../packages/contracts/behavior-defaults';
import {Field} from './ui';

type Props={config:BotConfig;onChange:(config:BotConfig)=>void;kind:'group'|'owner';metrics?:any};
export function AutonomyControls({config,onChange,kind,metrics}:Props){
 const b=config.behavior||{} as NonNullable<BotConfig['behavior']>;
 const update=(value:Partial<NonNullable<BotConfig['behavior']>>)=>onChange({...config,behavior:{...b,...value} as NonNullable<BotConfig['behavior']>});
 const allowedGroups=config.groups||[];
 const participatingGroups=b.groupParticipationGroups.filter(group=>allowedGroups.includes(group));
 if(kind==='owner')return <section className="panel" aria-label="定时关心主人"><h2>定时判断是否找主人聊天</h2><p>主人联系由自己的开关控制，独立于主动模式与群聊参与。仍遵守安静时段、每小时发送总额、每日联系额度和未回应保护。</p>
  <label className="toggle-row"><div><b>主动模式</b><small>控制真正的自主激活，由主AI自行决定行动或休息；主人联系、群聊参与各用自己的开关。关闭不丢弃原工具回执，也保留用户已授权的持久提醒。</small></div><input aria-label="主动模式" type="checkbox" checked={config.proactive} onChange={e=>onChange({...config,proactive:e.target.checked})}/></label>
  <label className="toggle-row"><div><b>定时关心主人</b><small>只向设置的主人发起私聊，需已有真实私聊记录。模型判断有自然动机才发；不使用主动联系概率抽签。</small></div><input aria-label="定时关心主人" type="checkbox" checked={b.ownerContactEnabled??behaviorDefaults.ownerContactEnabled} onChange={e=>update({ownerContactEnabled:e.target.checked})}/></label>
  <p>主人身份在人格与主人中统一设置；这里保留联系人判断条件。</p>
  {(b.ownerContactEnabled===false||!b.ownerUin||b.enabled===false)&&<p className="notice">暂不执行：{b.enabled===false?'聊天总开关已关闭':b.ownerContactEnabled===false?'定时关心主人已关闭':'尚未设置主人 QQ'}。设置的偏好会保留。</p>}
  <div className="form-grid"><Field label="主人判断间隔（分钟）" hint="默认30分钟；私聊或群里与主人真实互动也会刷新等待时间，不叠加其他定时联系间隔。"><input aria-label="主人判断间隔（分钟）" type="number" min={15} max={1440} value={b.ownerContactIntervalMinutes??30} onChange={e=>update({ownerContactIntervalMinutes:Number(e.target.value)})}/></Field>
   <Field label="主人安静多久后可联系（分钟）"><input aria-label="主人安静多久后可联系（分钟）" type="number" min={5} max={1440} value={b.ownerContactIdleMinutes??10} onChange={e=>update({ownerContactIdleMinutes:Number(e.target.value)})}/></Field>
   <Field label="每日主人判断上限" hint="判断调用的上限，不等于实际发消息数量。设0不调用；发送仍共用下方每日定时联系额度。"><input aria-label="每日主人判断上限" type="number" min={0} max={48} value={b.ownerContactDailyChecks??48} onChange={e=>update({ownerContactDailyChecks:Number(e.target.value)})}/></Field></div>
  <p>主人没有回应或明确拒绝时停止追问；在其他群与同一个主人交流也会推迟私聊。首次启用先等待一个判断间隔，不会立即发送。</p>
  <p role="status">最近主人判断：{metrics?.lastOwnerDecision?`${new Date(metrics.lastOwnerDecision.at*1000).toLocaleString()} · ${metrics.lastOwnerDecision.contact?'愿意联系，等待发送条件':'保持安静或请求未完成'}`:'暂无记录；需要开启、已有真实私聊并达到等待条件'}</p>
 </section>;
 return <><section className="panel" aria-label="QQ视频分析"><h2>QQ 视频分析</h2>
  <label className="toggle-row"><div><b>自动分析群聊视频</b><small>默认关闭。聊天开启时，私聊视频自动分析；开启此项后，白名单群的视频也会先交给 DSH 分析成简短文字，再按原有群聊规则决定是否回复。分析期间后续消息依次等待，会增加模型请求。</small></div><input aria-label="自动分析群聊视频" type="checkbox" checked={b.groupVideoAnalysisEnabled??behaviorDefaults.groupVideoAnalysisEnabled} onChange={e=>update({groupVideoAnalysisEnabled:e.target.checked})}/></label>
  <p>修改后请保存并应用，需使用可识图的 DSH 委托模型。关闭时保留未分析的视频标识，不把视频交给主线模型。</p>
 </section>{!allowedGroups.length?<section className="panel"><p>先在服务群范围中开启白名单群，再设置主动参与。</p></section>:<section className="panel" aria-label="白名单群自主参与"><h2>白名单群自主参与</h2><p>这是首次加入或结束后重新加入话题。正常 @ 回复、引用回复与已开始的跟聊走各自链路，不重复等待自主入场的判断间隔。</p>
  <label className="toggle-row"><div><b>群语义参与判断</b><small>判断话题是否与自己有关，或自己是否想参与；替代随机搭话入口，不新增常驻模型。</small></div><input aria-label="群语义参与判断" type="checkbox" checked={b.groupParticipationEnabled??behaviorDefaults.groupParticipationEnabled} onChange={e=>update({groupParticipationEnabled:e.target.checked})}/></label>
  <Field label="主动参与的群" hint="从已开启的白名单群中选择，最多两个。">{allowedGroups.map(group=><label key={group} className="toggle-row"><span>{group}</span><input type="checkbox" aria-label={'主动参与群 '+group} checked={participatingGroups.includes(group)} disabled={!participatingGroups.includes(group)&&participatingGroups.length>=2} onChange={e=>update({groupParticipationGroups:e.target.checked?[...b.groupParticipationGroups.filter(g=>allowedGroups.includes(g)),group].slice(0,2):b.groupParticipationGroups.filter(g=>g!==group)})}/></label>)}</Field>
  <div className="form-grid"><Field label="群判断最短间隔（分钟）" hint="有新消息，且距上次判断或本群最近真实互动至少这么久；两项同时满足。冷却内收到的消息会保留，到期自动判断，无需再发一条；真实聊天会刷新，普通旁观消息不会刷新。"><input aria-label="群判断最短间隔（分钟）" type="number" min={10} max={1440} value={b.groupParticipationIntervalMinutes??10} onChange={e=>update({groupParticipationIntervalMinutes:Number(e.target.value)})}/></Field>
   <Field label="参与风格"><select aria-label="参与风格" value={b.groupParticipationStyle||'active'} onChange={e=>update({groupParticipationStyle:e.target.value as 'reserved'|'natural'|'active'})}><option value="reserved">保守：有明确补充再参与</option><option value="natural">自然：兴趣、观点和气氛综合判断</option><option value="active">活跃：更愿意分享相关反应</option></select></Field></div>
  <label className="toggle-row"><div><b>允许旁观补充别人之间的对话</b><small>默认关闭；开启后仍由模型判断相关性，不能替别人回答或冒充群成员。</small></div><input aria-label="允许旁观补充别人之间的对话" type="checkbox" checked={!!b.groupParticipationOtherConversations} onChange={e=>update({groupParticipationOtherConversations:e.target.checked})}/></label>
  <details className="advanced"><summary>参与判断的成本与范围</summary><div className="form-grid"><Field label="判断参考消息数"><input aria-label="判断参考消息数" type="number" min={3} max={30} value={b.groupDecisionContextMessages??12} onChange={e=>update({groupDecisionContextMessages:Number(e.target.value)})}/></Field><Field label="群判断超时（秒）" hint="超时保持沉默，保留配置的判断间隔；不影响正常被叫回复。"><input aria-label="群判断超时（秒）" type="number" min={1} max={15} value={b.groupDecisionTimeoutSeconds??10} onChange={e=>update({groupDecisionTimeoutSeconds:Number(e.target.value)})}/></Field></div><p>每群独立计时，A群不会推迟B群。各群自主入场与定时联系共享每机器人每小时自主发言上限；判断后沉默不扣发言名额，正在跟聊不扣新插话名额。</p></details>
  <p role="status">最近群判断：{metrics?.lastGroupDecision?`${new Date(metrics.lastGroupDecision.at*1000).toLocaleString()} · 群 ${metrics.lastGroupDecision.group} · ${metrics.lastGroupDecision.reply?'愿意参与':'保持安静或请求未完成'}`:'暂无记录；等待白名单内新消息及间隔到期'}</p>
 </section>}</>;
}
