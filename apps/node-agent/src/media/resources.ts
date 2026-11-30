/** Host-owned media binaries and Guard configuration, shared by QQ and Bilibili. */
import path from 'node:path';
import {readFile,access} from 'node:fs/promises';
import {MediaError} from '../../../../packages/shared/media-error.js';
import {managedProcess,mediaAdmission} from './lifecycle.js';

export type MediaResources={cgroupRoot?:string;guardRoot:string;ffmpeg:string;ffprobe:string;asr?:{executable:string;args:string[];checkArgs?:string[];timeoutMs?:number}};
export async function mediaResources(root:string):Promise<MediaResources>{
 const file=path.join(root,'media-resources.json');let saved:any={};
 try{saved=JSON.parse(await readFile(file,'utf8'))}catch(e){if((e as any).code!=='ENOENT')throw new MediaError('media_configuration','媒体资源配置无法读取')}
 return{asr:saved.asr,cgroupRoot:process.env.FISHBOT_MEDIA_CGROUP_ROOT||saved.cgroupRoot,guardRoot:process.env.FISHBOT_MEMORY_GUARD_ROOT||saved.guardRoot||'/var/lib/fishbot-memory-control',ffmpeg:process.env.FISHBOT_FFMPEG||saved.ffmpeg||(process.platform==='win32'?'ffmpeg.exe':'/usr/bin/ffmpeg'),ffprobe:process.env.FISHBOT_FFPROBE||saved.ffprobe||(process.platform==='win32'?'ffprobe.exe':'/usr/bin/ffprobe')};
}
export async function mediaReadiness(root:string){
 try{
  const r=await mediaResources(root);await mediaAdmission(r.guardRoot,r.cgroupRoot||'');
  for(const [label,executable] of [['ffmpeg',r.ffmpeg],['ffprobe',r.ffprobe]]){
   if(!path.isAbsolute(executable))throw new MediaError('media_executable_required','必须配置FFmpeg/ffprobe绝对路径');
   await access(executable);const output=await managedProcess(executable,['-version'],{cwd:root,signal:AbortSignal.timeout(8000),timeoutMs:7000,cgroupRoot:r.cgroupRoot,jobId:'ready-'+label,maxOutput:32768});
   if(!output.stdout.includes(label+' version'))throw new MediaError('media_binary_invalid','媒体可执行文件版本无法核实');
  }
  return{ready:true,code:'ready',reason:'FFmpeg/ffprobe与受监督进程树已通过本机准入；模型接口支持仍以真实执行为准',asrConfigured:!!r.asr?.executable};
 }catch(error){return{ready:false,code:error instanceof MediaError?error.code:'media_dependency_unavailable',reason:error instanceof MediaError?error.message:'FFmpeg/ffprobe或受监督进程依赖不可用',asrConfigured:false}}
}
export async function mediaAvailable(root:string){return(await mediaReadiness(root)).ready}
