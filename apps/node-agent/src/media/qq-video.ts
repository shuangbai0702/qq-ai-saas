/** Incoming QQ video evidence. No Journal, task scheduler or conversation copy. */
import path from 'node:path';
import {randomUUID} from 'node:crypto';
import {mkdir,readFile,stat,statfs} from 'node:fs/promises';
import {MediaError} from '../../../../packages/shared/media-error.js';
import {downloadMedia,managedProcess,mediaAdmission,mediaWorkspace,qqVideoUrl,monitorMediaResources} from './lifecycle.js';
import {mediaResources} from './resources.js';
import {probeVideo,extractVideoFrames,transcribeVideo,jpegDimensions,type MediaRun} from './video-frames.js';

export type QqVideoEvidence={images:{mimeType:string;width:number;height:number;data:string}[];text:string;coverage:string};
export async function withQqVideo<T>(root:string,url:string,parent:AbortSignal,consume:(evidence:QqVideoEvidence,signal:AbortSignal)=>Promise<T>,io:{download?:typeof downloadMedia;process?:typeof managedProcess;admit?:typeof mediaAdmission}={}){
 qqVideoUrl(url);parent.throwIfAborted();
 const resources=await mediaResources(root),admit=io.admit||mediaAdmission;
 await admit(resources.guardRoot,resources.cgroupRoot||'');
 const base=path.join(root,'media-tasks');await mkdir(base,{recursive:true});
 const space=await statfs(base);if(Number(space.bavail)*Number(space.bsize)<320*1048576)throw new MediaError('disk_wait','媒体临时空间不足');
 const monitor=monitorMediaResources(parent,resources.guardRoot,resources.cgroupRoot||''),signal=monitor.signal;
 try{return await mediaWorkspace(base,async dir=>{
  const id='qqvideo-'+randomUUID(),file=path.join(dir,'video.mp4'),budget={remaining:64*1048576,received:0};
  const run:MediaRun=async(exe,args,label,maxOutput=65536,timeoutMs=45000)=>{
   signal.throwIfAborted();await admit(resources.guardRoot,resources.cgroupRoot||'');
   return (io.process||managedProcess)(exe,args,{cwd:dir,signal,timeoutMs,cgroupRoot:resources.cgroupRoot,jobId:id+'-'+label,maxOutput,recoveryRoot:path.join(root,'media-process-owners')});
  };
  await (io.download||downloadMedia)(url,file,budget,signal,0,'qq');
  const track=await probeVideo(file,resources,run),duration=track.duration;
  if(!Number.isFinite(duration)||duration<=0)throw new MediaError('media_invalid','视频时长无法核实');
  const count=Math.min(12,Math.max(4,Math.ceil(duration/10))),times=Array.from({length:count},(_,i)=>i*duration/count);
  const extracted=await extractVideoFrames(file,dir,track,{start:0,end:duration,times},resources,run,signal);
  if(!extracted.frames.length)throw new MediaError('frames_missing','未提取到可确认视频画面');
  let audioText='',audioCoverage=track.hasAudio?'音频未分析':'未发现音轨';
  if(track.hasAudio&&resources.asr?.executable){
   try{
    const seconds=Math.min(duration,180),segments=await transcribeVideo(file,dir,0,seconds,resources,run);
    audioText=segments.map(s=>`${s.start.toFixed(2)}–${s.end.toFixed(2)}秒：${s.text}`).join('\n');
    audioCoverage=segments.length?(seconds<duration?'语音仅前180秒转写':'语音为ASR转写'):'未识别到语音，不能据此判断没有声音';
   }catch(error){signal.throwIfAborted();audioCoverage='语音转写失败，音频内容未知';}
  }
  let bytes=0;
  const images=[];
  for(const frame of extracted.frames){
   if((await stat(frame.file)).size>196608)throw new MediaError('frames_too_large','视频帧超过上传额度');
   const data=await readFile(frame.file);bytes+=data.length;
   if(bytes>4*1048576)throw new MediaError('frames_too_large','视频帧超过总上传额度');
   images.push({mimeType:'image/jpeg',...jpegDimensions(data),data:data.toString('base64')});
  }
  signal.throwIfAborted();
  const coverage='画面为抽帧；'+audioCoverage;
  const text=`视频时长${duration.toFixed(2)}秒。按附图顺序的实际源帧时间：${extracted.frames.map(f=>f.pts.toFixed(2)).join('、')}秒。${coverage}。抽帧之间的连续动作未验证。`+
   (extracted.missing.length?`有${extracted.missing.length}个采样位置未取得独立画面。`:'')+(audioText?'\n语音转写（可能有识别错误）：\n'+audioText:'');
  const result=await consume({images,text,coverage},signal);signal.throwIfAborted();return result;
 });}finally{monitor.close()}
}
