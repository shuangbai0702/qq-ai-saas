/** The user-owned tool region. Never excludes other behavior permissions. */
import {createHash} from 'node:crypto';

export function toolConfigValue(config:any){
 return [config.toolPrompts?.dsh||'',...['webSearch','groupHistory','executionReview','favoriteAudit'].map(k=>config.delegatedCapabilities?.[k]!==false),config.behavior?.qzone??true,config.behavior?.qzoneVisibility??'friends'];
}
export const toolConfigHash=(config:any)=>createHash('sha256').update(JSON.stringify(toolConfigValue(config))).digest('hex');
export function withoutToolConfig(config:any){
 const {toolPrompts,delegatedCapabilities,behavior,...rest}=config;
 if(behavior){const {qzone,qzoneVisibility,...other}=behavior;return {...rest,behavior:other}}
 return rest;
}
