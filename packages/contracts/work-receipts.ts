import type {EffectStatus} from './autonomous.js';

export interface WorkEffect {
 id:string;
 source?:'dsh'|'bilibili';
 status:EffectStatus;
 receipt?:unknown;
}
export interface WorkOutcome {
 status:string;
 effects?:WorkEffect[];
 continuationAccepted?:boolean;
}
