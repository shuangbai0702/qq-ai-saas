import defaults from '../contracts/model-defaults.json' with {type:'json'};

/** Default output allowance (64K), including reasoning and answer tokens. */
export const DEFAULT_MODEL_OUTPUT_TOKENS=defaults.defaultOutputTokens;
/** Automatic fallback output allowance (32K) when an upstream rejects >32K max_tokens. */
export const FALLBACK_MODEL_OUTPUT_TOKENS=defaults.fallbackOutputTokens;
export const MIN_MODEL_OUTPUT_TOKENS=defaults.minOutputTokens;
export const MAX_MODEL_OUTPUT_TOKENS=defaults.maxOutputTokens;
/** Non-streaming video analysis waits for one complete JSON response. */
export const VIDEO_COMPLETION_TIMEOUT_MS=180_000;

export type ModelOutputRole='main'|'auxiliary'|'delegation'|'summary'|'favorite';
export type ModelOutputTokensMap=Partial<Record<ModelOutputRole,number>>;

const fallbackCaps=new Map<string,number>();
const cacheKey=(baseUrl:string,model:string)=>`${String(baseUrl||'').trim().replace(/\/+$/,'')}\0${String(model||'').trim()}`;

export function isValidOutputTokens(value:unknown):value is number{
 return typeof value==='number'&&Number.isSafeInteger(value)&&value>=MIN_MODEL_OUTPUT_TOKENS&&value<=MAX_MODEL_OUTPUT_TOKENS;
}

export function rememberedOutputLimit(baseUrl:string,model:string):number|undefined{
 if(!baseUrl||!model)return undefined;
 return fallbackCaps.get(cacheKey(baseUrl,model));
}

export function rememberOutputLimitFallback(baseUrl:string,model:string,limit=FALLBACK_MODEL_OUTPUT_TOKENS){
 if(!baseUrl||!model||!isValidOutputTokens(limit))return;
 const key=cacheKey(baseUrl,model);
 const existing=fallbackCaps.get(key);
 if(existing!==undefined&&existing<=limit)return;
 if(fallbackCaps.size>=256)fallbackCaps.delete(fallbackCaps.keys().next().value!);
 fallbackCaps.set(key,limit);
}

export function clearRememberedOutputLimits(){fallbackCaps.clear()}

const roleModelField:Record<Exclude<ModelOutputRole,'main'>,string>={
 auxiliary:'auxiliaryModel',
 delegation:'delegationModel',
 summary:'summaryModel',
 favorite:'favoriteModel',
};

/** Resolve the effective output token ceiling for a model role across TS callers. */
export function resolveModelOutputTokens(
 config:{baseUrl?:string;model?:string;auxiliaryModel?:string;delegationModel?:string;summaryModel?:string;favoriteModel?:string;modelOutputTokens?:ModelOutputTokensMap}|undefined,
 role:ModelOutputRole='main',
 override?:{baseUrl?:string;model?:string;upstreamMaxOutputTokens?:number},
):number{
 const baseUrl=override?.baseUrl??config?.baseUrl??'';
 const roleSpecific=role==='main'?undefined:(config as any)?.[roleModelField[role]];
 const model=override?.model??(roleSpecific||config?.model||'');
 const downgraded=rememberedOutputLimit(baseUrl,model);
 let limit:number|undefined;
 if(isValidOutputTokens(override?.upstreamMaxOutputTokens)){
  limit=override!.upstreamMaxOutputTokens;
 }else{
  const declared=config?.modelOutputTokens?.[role];
  if(isValidOutputTokens(declared))limit=declared;
  else if((role==='main'||!roleSpecific)&&isValidOutputTokens(config?.modelOutputTokens?.main))limit=config!.modelOutputTokens!.main;
 }
 const effective=limit??DEFAULT_MODEL_OUTPUT_TOKENS;
 return downgraded!==undefined?Math.min(effective,downgraded):effective;
}

/** True only when an upstream deterministically rejects max_tokens / max_completion_tokens with 400/422. */
export function isOutputLimitRejection(status:number,rawBody:string):boolean{
 if(status!==400&&status!==422)return false;
 let param='',message=String(rawBody||'');
 try{
  const parsed=JSON.parse(message);
  const err=parsed?.error&&typeof parsed.error==='object'?parsed.error:parsed;
  if(typeof err?.param==='string')param=err.param;
  if(typeof err?.message==='string')message=err.message;
 }catch{}
 const p=param.trim().toLowerCase().split('.')[0];
 if(p==='max_tokens'||p==='max_completion_tokens')return true;
 const lower=message.toLowerCase();
 if(/context_length_exceeded|maximum context length|context window|input tokens|prompt.*too long|content_filter|content_policy/.test(lower))return false;
 return /\b(?:max_tokens|max_completion_tokens|max_output_tokens|output_tokens|max output tokens|maximum output tokens)\b/.test(lower)
  &&/(?:valid range|range|exceed|exceeds|must be|less than|at most|maximum|limit|invalid|too large|too big|out of range|<=|not allowed|supported|between|greater than)/.test(lower);
}
