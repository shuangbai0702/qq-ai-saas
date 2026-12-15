/** Browser-safe values; provider support must still come from metadata. */
export const reasoningEfforts=['none','minimal','low','medium','high','xhigh','max'] as const;

/** Prefer a confirmed effort; accepting a parameter alone does not prove support. */
export function defaultReasoningEffort(model?:{reasoningSupported?:boolean;reasoningEfforts?:readonly string[]},purpose:'default'|'review'|'video'='default'){
 if(model?.reasoningSupported===false)return undefined;
 const order=purpose==='video'?['medium','high','xhigh','low','max'] as const:
  purpose==='review'?['low','medium','high','xhigh','max'] as const:['medium','low','high','max'] as const;
 return order.find(effort=>model?.reasoningEfforts?.includes(effort));
}
