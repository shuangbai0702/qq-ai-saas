import {useEffect,useLayoutEffect,useMemo,useRef,useState} from 'react';import {KeyRound,RefreshCw,Loader2} from 'lucide-react';import type {BotConfig} from '../../../packages/contracts/index';import {api} from './api';
import {defaultReasoningEffort,reasoningEfforts} from '../../../packages/shared/model-catalog-options';
import {DEFAULT_MODEL_OUTPUT_TOKENS,FALLBACK_MODEL_OUTPUT_TOKENS,isValidOutputTokens} from '../../../packages/shared/model-defaults';
import {normalizeModelBaseUrl} from '../../../packages/shared/model-url';
function clearSelection(config:BotConfig):BotConfig{return {...config,platformModel:false,model:'',auxiliaryModel:undefined,delegationModel:undefined,summaryModel:undefined,favoriteModel:undefined,reasoningEffort:undefined,reviewReasoningEffort:undefined,modelOutputTokens:undefined}}
function syncCatalogOutputTokens(config:BotConfig,models?:Array<{id:string;maxOutputTokens?:number}>):BotConfig['modelOutputTokens']{
 if(!Array.isArray(models)||!models.length)return config.modelOutputTokens;
 const resolved:NonNullable<BotConfig['modelOutputTokens']>={};
 const pairs:[keyof NonNullable<BotConfig['modelOutputTokens']>,string|undefined][]=[['main',config.model],['auxiliary',config.auxiliaryModel],['delegation',config.delegationModel],['summary',config.summaryModel],['favorite',config.favoriteModel]];
 for(const [role,id] of pairs){
  const max=id?models.find(m=>m.id===id)?.maxOutputTokens:undefined;
  if(isValidOutputTokens(max))resolved[role]=max;
 }
 return Object.keys(resolved).length?resolved:undefined;
}
export function ModelFields({cfg,setCfg,apiKey,setKey,hasKey=false,botId}:{cfg:BotConfig;setCfg:(c:BotConfig)=>void;apiKey:string;setKey:(s:string)=>void;hasKey?:boolean;botId?:string}){
 const source=useMemo(()=>({baseUrl:cfg.baseUrl,apiKey,hasKey,botId}),[cfg.baseUrl,apiKey,hasKey,botId]);
 const request=useRef<AbortController|null>(null),edited=useRef(false),latestCfg=useRef(cfg);latestCfg.current=cfg;
 const [lookup,setLookup]=useState<{source:typeof source;loading:boolean;catalog?:any}>();
 useLayoutEffect(()=>()=>{request.current?.abort();request.current=null},[source]);
 const compatible=lookup&&lookup.source.apiKey===source.apiKey&&lookup.source.botId===source.botId&&lookup.source.hasKey===source.hasKey&&(lookup.source.baseUrl===source.baseUrl||lookup.catalog?.baseUrl===source.baseUrl);
 const current=compatible?lookup:undefined;
 // A completed catalog can match a normalized URL. Loading belongs only
 // to the source instance that started the request and ends on cleanup.
 const catalog=current?.catalog,loading=current?.loading===true&&current.source===source;
 let validUrl=false;
 try{normalizeModelBaseUrl(cfg.baseUrl);validUrl=true}catch{}
 const canRefresh=validUrl&&!!(apiKey.trim()||(hasKey&&botId));
 useEffect(()=>{if(!edited.current||!canRefresh)return;const timer=setTimeout(()=>{edited.current=false;void refreshModels()},700);return()=>clearTimeout(timer)},[source,canRefresh]);
 async function refreshModels(){
  if(!canRefresh||request.current)return;
  const controller=new AbortController();
  request.current=controller;
  setLookup({source,loading:true});
  const stillCurrent=()=>request.current===controller&&!controller.signal.aborted;
  try{
   const result=await api('/model-catalog',{baseUrl:source.baseUrl,...(source.apiKey?{apiKey:source.apiKey}:{}),...(source.botId?{botId:source.botId}:{})},'POST',controller.signal);
   if(stillCurrent()){
    setLookup({source,loading:false,catalog:result});
    if(result.ok){
     const next={...latestCfg.current,platformModel:false,baseUrl:result.baseUrl||latestCfg.current.baseUrl};
     next.reviewReasoningEffort=defaultReasoningEffort(result.models?.find((m:any)=>m.id===(next.auxiliaryModel||next.model)),'review')??null;
     next.modelOutputTokens=syncCatalogOutputTokens(next,result.models);
     setCfg(next);
    }
   }
  }catch(e){
   if(stillCurrent())setLookup({source,loading:false,catalog:{models:[],message:(e as Error).message}});
  }finally{
   if(stillCurrent())request.current=null;
  }
 }
 const discoveryHint=!validUrl?'请输入有效的 API Base URL。':canRefresh?'点击刷新，获取可选模型。':'填写 API Key 后，即可刷新模型列表。';
 const selected=catalog?.models?.find((m:any)=>m.id===cfg.model),declared=selected?.reasoningEfforts as BotConfig['reasoningEffort'][]|undefined;
 const effortLabels:Record<string,string>={none:'不思考',minimal:'极低',low:'低',medium:'中',high:'高',xhigh:'很高',max:'最高'};
 const choices=declared??(selected?.reasoningSupported===false?[]:reasoningEfforts);
 return <><div className="form-grid"><label className="field"><span>模型供应商</span><select value={cfg.provider} onChange={e=>{edited.current=true;setCfg(clearSelection({...cfg,provider:e.target.value as BotConfig['provider'],baseUrl:e.target.value==='deepseek'?'https://api.deepseek.com/v1':e.target.value==='openai'?'https://api.openai.com/v1':cfg.baseUrl}))}}><option value="deepseek">DeepSeek</option><option value="openai">OpenAI</option><option value="custom">自定义 OpenAI 兼容接口</option></select></label></div>
 <label className="field"><span>API Base URL</span><input type="text" inputMode="url" maxLength={6000} spellCheck={false} value={cfg.baseUrl} onChange={e=>{edited.current=true;setCfg(clearSelection({...cfg,baseUrl:e.target.value}))}}/><small>可直接粘贴地址；填写 Key 后自动整理并探测接口，成功后自动回填。</small></label>
 <label className="field"><span>API Key</span><div className="input-icon"><KeyRound size={16}/><input aria-label="API Key" type="password" autoComplete="new-password" value={apiKey} onChange={e=>{edited.current=true;setCfg(clearSelection(cfg));setKey(e.target.value)}} placeholder={hasKey?'已保存 · 输入新 Key 可替换':'sk-…（可稍后填写）'}/></div><small>{hasKey?'已加密保存。留空保留原 Key；任何页面均不回显原文。':'由你提供模型 Key，加密保存；模型用量由供应商计费。'}</small></label>
 <p className="model-setup-help">还没有 URL 和 Key？请先到你选择的模型服务商控制台，开通 API 并创建密钥。URL 填文档中的 OpenAI 兼容接口地址（通常以 /v1 结尾），不要填官网首页或聊天页面；Key 填该服务商生成的 API 密钥，不是账号密码。两者必须来自同一服务商；密钥不要分享给他人。填写后刷新下方模型列表，再选择模型。</p>
 <div className="model-discovery"><div className="model-discovery-status" role="status">{loading?<><Loader2 className="spin" size={14}/>正在获取可用模型…</>:catalog?.message||discoveryHint}</div><button type="button" className="secondary" disabled={loading||!canRefresh} onClick={()=>void refreshModels()}><RefreshCw size={13}/>刷新模型列表</button><label className="field"><span>选择模型</span><select aria-label="选择模型" disabled={loading||!catalog?.models?.length} value={cfg.model} onChange={e=>{const next:BotConfig={...cfg,platformModel:false,model:e.target.value,reasoningEffort:defaultReasoningEffort(catalog?.models?.find((m:any)=>m.id===e.target.value)),reviewReasoningEffort:defaultReasoningEffort(catalog?.models?.find((m:any)=>m.id===(cfg.auxiliaryModel||e.target.value)),'review')??null};next.modelOutputTokens=syncCatalogOutputTokens(next,catalog?.models);setCfg(next)}}><option value="">{catalog?.models?.length?'请选择模型':'请先获取 API 模型列表'}</option>{cfg.model&&!catalog?.models?.some((m:any)=>m.id===cfg.model)&&<option value={cfg.model} disabled>已保存：{cfg.model}（待列表核对）</option>}{catalog?.models?.map((m:any)=><option key={m.id} value={m.id}>{m.id}</option>)}</select><small>只读取供应商列表，不会自动切换已选模型或发起收费推理。不预选任何模型；新配置必须从当前接口返回的列表中选择。获取失败可刷新重试。{cfg.model?` 输出/思考上限：${selected?.maxOutputTokens??cfg.modelOutputTokens?.main?`上游声明 ${selected?.maxOutputTokens??cfg.modelOutputTokens?.main} tokens`:`默认 ${DEFAULT_MODEL_OUTPUT_TOKENS} tokens（不支持时自动降级 ${FALLBACK_MODEL_OUTPUT_TOKENS}）`}。`:''}</small></label></div>
 <label className="field"><span>模型思考强度</span><select aria-label="模型思考强度" value={cfg.reasoningEffort??''} onChange={e=>{const next={...cfg,platformModel:false};if(e.target.value)next.reasoningEffort=e.target.value as BotConfig['reasoningEffort'];else delete next.reasoningEffort;setCfg(next)}}><option value="">跟随供应商默认（不传参数）</option>{cfg.reasoningEffort&&!choices.includes(cfg.reasoningEffort)&&<option value={cfg.reasoningEffort}>当前：{effortLabels[cfg.reasoningEffort]} · 不在API声明范围</option>}{choices.map(effort=><option key={effort} value={effort}>{effortLabels[effort!]} · {effort}{declared?'':'（手动，未声明档位）'}</option>)}</select><small>{declared?.length?'API声明允许的档位：'+declared.map(v=>effortLabels[v!]).join('、')+'；声明不等于已通过实际推理验证。':selected?.reasoningSupported===false?'API声明不支持思考强度设置，请使用供应商默认。':selected?.reasoningSupported?'API声明支持推理，但未列出允许的强度；手动档位需以供应商文档和实际调用为准。':'API未提供思考强度能力信息；可保留默认，或按供应商文档手动设置。不会根据模型名称猜测支持范围。'}</small></label>
 <p className="muted">发送前小复核按接口声明优先使用低、中、高、很高、最高；未声明档位时跟随供应商默认。</p>
 <details className="advanced"><summary>高级：按用途选择模型</summary><p>共用上方接口和密钥；留空沿用默认模型，不影响主聊天模型。</p><div className="form-grid">{([['delegationModel','委托执行'],['auxiliaryModel','所有辅助判断'],['summaryModel','上下文压缩'],['favoriteModel','后台表情语义']] as const).map(([key,label])=><label className="field" key={key}><span>{label}</span><select aria-label={label+'模型'} value={cfg[key]??''} disabled={loading||!cfg.model||!catalog?.models?.length} onChange={e=>{const next={...cfg,platformModel:false};if(e.target.value)next[key]=e.target.value;else delete next[key];if(key==='auxiliaryModel')next.reviewReasoningEffort=defaultReasoningEffort(catalog?.models?.find((m:any)=>m.id===(next.auxiliaryModel||next.model)),'review')??null;next.modelOutputTokens=syncCatalogOutputTokens(next,catalog?.models);setCfg(next)}}><option value="">{cfg.model?'跟随主模型：'+cfg.model:'请先选择主模型'}</option>{cfg[key]&&!catalog?.models?.some((m:any)=>m.id===cfg[key])&&<option value={cfg[key]} disabled>当前：{cfg[key]}（待列表核对）</option>}{catalog?.models?.map((m:any)=><option key={m.id} value={m.id}>{m.id}</option>)}</select></label>)}</div></details></>;
}
