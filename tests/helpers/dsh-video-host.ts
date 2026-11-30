/** Controlled bridge fixture: real DSH and FFmpeg, no QQ or paid provider. */
import path from 'node:path';
import {mkdir,writeFile,copyFile} from 'node:fs/promises';
import {execFile} from 'node:child_process';
import {promisify} from 'node:util';
import {DshHost} from '../../apps/node-agent/src/dsh-host.js';
import {withQqVideo} from '../../apps/node-agent/src/media/qq-video.js';
import {managedProcess} from '../../apps/node-agent/src/media/lifecycle.js';

const [root,botRoot,port]=process.argv.slice(2);
const resourceFile=process.env.FISHBOT_TEST_MEDIA_RESOURCES_FILE;
const resources=resourceFile?JSON.parse(await (await import('node:fs/promises')).readFile(resourceFile,'utf8')):
 {ffmpeg:process.env.FISHBOT_FFMPEG||(process.platform==='win32'?'ffmpeg.exe':'/usr/bin/ffmpeg'),ffprobe:'fixture-probe'};
resources.guardRoot=path.join(root,'guard');await mkdir(resources.guardRoot,{recursive:true});
await writeFile(path.join(resources.guardRoot,'armed'),'');await writeFile(path.join(resources.guardRoot,'guard-heartbeat'),'');
const heartbeat=setInterval(()=>void writeFile(path.join(resources.guardRoot,'guard-heartbeat'),'').catch(()=>{}),1000);heartbeat.unref();
await writeFile(path.join(root,'media-resources.json'),JSON.stringify(resources));
const source=path.join(root,'fixture.mp4');
await promisify(execFile)(resources.ffmpeg,['-hide_banner','-nostdin','-loglevel','error','-threads','1','-filter_threads','1','-f','lavfi','-i','testsrc2=size=320x240:rate=5','-t','4','-c:v','libx264','-threads','1','-pix_fmt','yuv420p','-y',source],{windowsHide:true,timeout:20000});
const bot={id:'bot',tenant_id:'tenant',generation:1,revision:1,desired_state:'running',runtime_mode:'dedicated'};
const agent:any={root,key:Buffer.alloc(32,1),closed:false,
 context:async()=>({root:botRoot,apiKey:'video-fixture-key',config:{baseUrl:`http://127.0.0.1:${port}/v1`,model:'fixture',delegationModel:'video-fixture',toolPrompts:{dsh:'UNRELATED_DSH_TOOL_PROMPT'},behavior:{}}}),
 db:{query:async(sql:string)=>sql.includes('SELECT ai_port')?[{ai_port:Number(port)-1,token:'fixture-ipc'}]:[bot]},
 bilibili:{repo:{settings:async()=>({config:{enabled:false}})},catalog:()=>[]}};
process.env.FISHBOT_MODEL_ALLOWED_PRIVATE_ORIGINS=`http://127.0.0.1:${port}`;
const host=new DshHost(agent,async()=>({discover:async()=>[],close:async()=>{}}),{port:0,
 videoEvidence:(r,url,signal,consume)=>withQqVideo(r,url,signal,consume,{
  download:async(_url,file)=>{await copyFile(source,file)},
  process:async(exe,args,options)=>{
   // Default fixture lacks ffprobe; container metadata is fixed by generation
   // above. All frame decoding and the SDK HTTP requests are real.
   if(exe==='fixture-probe')return{stdout:JSON.stringify({streams:[{codec_type:'video',width:320,height:240}],format:{duration:4}}),stderr:'',pid:1};
   return managedProcess(exe,args,options);
  },
 })});
await host.start();
console.log('VIDEO_HOST_READY');
process.stdin.resume();
process.stdin.once('end',()=>void host.stop().then(()=>{clearInterval(heartbeat)}));
