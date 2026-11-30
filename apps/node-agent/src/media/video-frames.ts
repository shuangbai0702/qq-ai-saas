/** Decode evidence once, independent of the protocol that supplied the video. */
import path from 'node:path';
import {access,readFile,stat} from 'node:fs/promises';
import {MediaError} from '../../../../packages/shared/media-error.js';
import {modelImageTargetEdge} from '../../../../packages/shared/model-media.js';
import {asrSegments} from './asr.js';
import type {MediaResources} from './resources.js';

export type MediaRun=(exe:string,args:string[],id:string,maxOutput?:number,timeoutMs?:number)=>Promise<{stdout:string;stderr:string}>;
export async function probeVideo(input:string,resources:MediaResources,run:MediaRun){
 const probe=await run(resources.ffprobe,['-v','error','-threads','1','-show_entries','stream=codec_type,width,height:format=duration','-of','json','-format_whitelist','mov,flv',input],'probe');
 let metadata:any;try{metadata=JSON.parse(probe.stdout)}catch{throw new MediaError('media_invalid','媒体容器无法核实')}
 const track=(metadata.streams||[]).find((s:any)=>s.codec_type==='video');
 if(!track||!Number.isSafeInteger(track.width)||track.width<1||!Number.isSafeInteger(track.height)||track.height<1)throw new MediaError('media_invalid','原始视频轨道或画面尺寸无法核实');
 return{width:track.width as number,height:track.height as number,duration:Number(metadata.format?.duration),hasAudio:metadata.streams.some((s:any)=>s.codec_type==='audio')};
}
export async function extractVideoFrames(input:string,dir:string,track:{width:number;height:number},request:{start:number;end:number;times:number[];crop?:{x:number;y:number;width:number;height:number}},resources:MediaResources,run:MediaRun,signal:AbortSignal){
 const {start,end,times, crop:roi}=request;
 if(roi&&(![roi.x,roi.y,roi.width,roi.height].every(Number.isFinite)||roi.x<0||roi.y<0||roi.width<=0||roi.height<=0||roi.x+roi.width>1||roi.y+roi.height>1))throw new MediaError('crop_invalid','归一化裁切矩形超出源画面或尺寸无效');
 const crop=roi?{x:Math.floor(roi.x*track.width),y:Math.floor(roi.y*track.height),width:Math.floor(roi.width*track.width),height:Math.floor(roi.height*track.height)}:null;
 if(crop&&(crop.width<1||crop.height<1||crop.x+crop.width>track.width||crop.y+crop.height>track.height))throw new MediaError('crop_invalid','裁切区域不足一个源像素或超出源画面');
 const edge=modelImageTargetEdge(Math.max(crop?.width??track.width,crop?.height??track.height)),cropFilter=crop?`crop=${crop.width}:${crop.height}:${crop.x}:${crop.y}:exact=1,`:'',frames:{file:string;requested:number;pts:number}[]=[],missing:{requested:number;reason:string}[]=[];
 for(let i=0;i<times.length;i++){
  signal.throwIfAborted();const requested=times[i],file=path.join(dir,`frame-${i}.jpg`);
  let output;try{output=await run(resources.ffmpeg,['-hide_banner','-nostdin','-loglevel','info','-threads','1','-filter_threads','1','-ss',String(requested),'-copyts','-format_whitelist','mov,flv','-i',input,'-an','-vf',`${cropFilter}showinfo,scale=${edge}:${edge}:force_original_aspect_ratio=decrease`,'-frames:v','1','-q:v','5',file],'frame'+i)}catch(error){signal.throwIfAborted();if(error instanceof MediaError&&error.code==='media_process_failed'){missing.push({requested,reason:'该位置解码失败；没有可确认帧'});continue}throw error}
  const pts=Number(/\bpts_time:([\d.e+-]+)/.exec(output.stderr)?.[1]);
  if(!Number.isFinite(pts)||pts<start||pts>=end||frames.some(f=>Math.abs(f.pts-pts)<0.00001)){missing.push({requested,reason:'没有可验证的独立源PTS或已超出范围'});continue}
  try{await access(file)}catch{missing.push({requested,reason:'该位置无可用解码帧'});continue}
  frames.push({file,requested,pts});
 }
 return{frames,missing,edge,crop,sourceSize:{width:track.width,height:track.height}};
}

export async function transcribeVideo(input:string,dir:string,start:number,duration:number,resources:MediaResources,run:MediaRun){
 if(!resources.asr||!path.isAbsolute(resources.asr.executable)||!Array.isArray(resources.asr.args))throw new MediaError('asr_not_configured','真实ASR组件尚未配置');
 const wav=path.join(dir,'audio.wav'),out=path.join(dir,'asr.json');
 await run(resources.ffmpeg,['-hide_banner','-nostdin','-loglevel','error','-threads','1','-ss',String(start),'-format_whitelist','mov,flv','-i',input,'-t',String(duration),'-vn','-ac','1','-ar','16000',wav],'audio');
 if((await stat(wav)).size>duration*32000+1048576)throw new MediaError('audio_too_large','解码音轨超过片段额度');
 const args=resources.asr.args.map(a=>String(a).replaceAll('{audio}',wav).replaceAll('{output}',out));
 const timeout=resources.asr.timeoutMs??45000;if(!Number.isSafeInteger(timeout)||timeout<1000||timeout>180000)throw new MediaError('media_configuration','ASR超时配置必须在1000～180000毫秒内');
 await run(resources.asr.executable,args,'asr',65536,timeout);
 if((await stat(out)).size>262144)throw new MediaError('asr_invalid','ASR输出超过额度');
 let transcript;try{transcript=JSON.parse(await readFile(out,'utf8'))}catch{throw new MediaError('asr_invalid','ASR未返回有效JSON')}
 return asrSegments(transcript,duration);
}

export function jpegDimensions(data:Buffer){
 let at=2;
 while(at+8<data.length){
  if(data[at++]!==0xff)continue;const marker=data[at++];if(marker===0xd8||marker===0xd9)continue;
  const size=data.readUInt16BE(at);if([0xc0,0xc1,0xc2].includes(marker))return{width:data.readUInt16BE(at+5),height:data.readUInt16BE(at+3)};
  if(size<2)break;at+=size;
 }
 throw new MediaError('frames_invalid','帧图像尺寸无法核实');
}
