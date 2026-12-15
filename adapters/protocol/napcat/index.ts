import {runtimeIpc} from '../../../packages/shared/runtime-ipc.js';
import {protocolCapabilities} from '../../../packages/contracts/index.js';
import {createHash,randomBytes} from 'node:crypto';import path from 'node:path';import {readFile,writeFile,mkdir,access} from 'node:fs/promises';
import {atomicJson} from '../../../packages/shared/fs-atomic.js';
import type {ProtocolAdapter,ProtocolContext,LoginSnapshot,Health,ProcessHostLike} from '../../../packages/contracts/index.js';
import {withNapcatSettings,type NapcatSettings} from './egress.js';
import {proxyPort,initialEgress,nextEgress,observeEgress} from '../egress.js';

function hasQuickLoginUin(list:unknown,uin:string):boolean{
 const items=Array.isArray(list)?list:Array.isArray((list as any)?.data)?(list as any).data:Array.isArray((list as any)?.list)?(list as any).list:[];
 return items.some((entry:any)=>typeof entry==='string'||typeof entry==='number'?String(entry)===uin:entry&&typeof entry==='object'&&(String(entry.uin||'')===uin||String(entry.account||'')===uin));
}

export class NapCatAdapter implements ProtocolAdapter{
 resumeAttempts=new Map<string,string>();
 credentials=new Map<string,{credential:string;until:number}>();
 savedIdentities=new Map<string,string>();
 constructor(private host:ProcessHostLike,private settingsRoot:string){}
 async settings(ctx:ProtocolContext):Promise<NapcatSettings>{
  const file=path.join(this.settingsRoot,`${ctx.botId}.json`);
  return withNapcatSettings(file,async existing=>{let s=existing;if(!s){
   const runtimeDir=path.resolve(process.env.NAPCAT_RUNTIME_DIR||(process.platform==='win32'?'references/napcat-windows-node':'references/napcat-linux-node'));
   try{await access(path.join(runtimeDir,'fishbot-upstream.json'))}catch{throw new Error('NapCat便携运行环境未安装：运行 python scripts/napcat-setup.py；不会使用已有桌面QQ')}
   s={url:`http://127.0.0.1:${ctx.protocolPort}/api`,webuiToken:randomBytes(32).toString('hex'),runtimeDir,launcher:path.join(runtimeDir,process.platform==='win32'?'node.exe':'node'),args:[path.resolve('adapters/protocol/napcat/runner.mjs')]};

  }
  const u=new URL(s.url);if(u.hostname!=='127.0.0.1'||u.protocol!=='http:')throw new Error('NapCat管理端点仅允许本机HTTP');return{settings:s,result:s}})
 }
 async request(ctx:ProtocolContext,action:string,body:unknown={},retry=true):Promise<any>{
  const settings=await this.settings(ctx),url=new URL(settings.url);
  const port=Number(url.port||80),base=url.pathname.replace(/\/$/,'');
  let credential=this.credentials.get(ctx.botId);
  if(!credential||credential.until<Date.now()){
   const hash=createHash('sha256').update(settings.webuiToken+'.napcat').digest('hex');
   const response=await runtimeIpc(port,base+'/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},body:{hash},timeoutMs:4000});
   const data=await response.json();
   if(!response.ok||!data.data?.Credential)throw new Error('NapCat管理认证失败');
   credential={credential:data.data.Credential,until:Date.now()+3000000};
   this.credentials.set(ctx.botId,credential);
  }
  const headers={'Content-Type':'application/json',Authorization:'Bearer '+credential.credential};
  const response=await runtimeIpc(port,base+action,{method:'POST',headers,body,timeoutMs:4000});
  const data=await response.json();
  if(!response.ok||data.code!==0){
   if(retry&&String(data.message).includes('Unauthorized')){
    if(this.credentials.get(ctx.botId)===credential)this.credentials.delete(ctx.botId);
    return this.request(ctx,action,body,false);
   }
   throw new Error('NapCat管理请求失败：'+(data.message||'unknown'));
  }
  return data.data;
 }
 async provision(ctx:ProtocolContext){await this.writeManifest(ctx,await this.settings(ctx))}
 private async writeManifest(ctx:ProtocolContext,s:NapcatSettings){
  const port=proxyPort();
  if(s.egress?.route==='huawei'&&!port)throw new Error('华为云出口的本机 SOCKS5 端口未配置');
  await mkdir(path.join(ctx.root,'qq'),{recursive:true});const u=new URL(s.url);
  await writeFile(path.join(ctx.root,'napcat-platform.json'),JSON.stringify({botId:ctx.botId,resume:ctx.loginIntent!=='qr',expectedUin:ctx.expectedUin,dataDir:path.join(ctx.root,'qq'),runtimeDir:s.runtimeDir,network:s.egress?.route==='huawei'?{mode:'socks5',host:'127.0.0.1',port}:{mode:'direct'},reverseWs:{url:`ws://127.0.0.1:${ctx.aiPort}/ws`,token:ctx.token},management:{host:'127.0.0.1',port:Number(u.port),token:s.webuiToken}}),{mode:0o600});
 }
 async beginLogin(ctx:ProtocolContext){
  await this.settings(ctx);
  await withNapcatSettings(path.join(this.settingsRoot,`${ctx.botId}.json`),async(settings,save)=>{
   if(!settings)throw new Error('NapCat配置不存在');
   // Reattaching an independent QQ never selects or changes its running route.
   if(await this.host.inspect(ctx.botId,'protocol'))return{settings,result:undefined};
   if(!settings.launcher)throw new Error('NapCat需配置独立受控launcher后才能在网页登录，避免无法撤销外部会话');
   if(proxyPort()||settings.egress)settings.egress=nextEgress(settings.egress||initialEgress());
   if(settings.egress)delete settings.egress.process;
   await save(settings);await this.writeManifest(ctx,settings);this.credentials.delete(ctx.botId);
   const childEnv:NodeJS.ProcessEnv={...process.env,NAPCAT_PLATFORM_MANIFEST:path.join(ctx.root,'napcat-platform.json'),LD_LIBRARY_PATH:settings.runtimeDir};
   delete childEnv.MASTER_KEY;delete childEnv.DATABASE_URL;delete childEnv.EULER_SIGNER_TOKEN;
   await this.host.start(ctx.botId,'protocol',settings.launcher,[...(settings.args||[]),path.join(ctx.root,'napcat-platform.json')],ctx.root,childEnv,[settings.webuiToken,ctx.token]);
   if(settings.egress){const process=await this.host.record(ctx.botId,'protocol');if(!process?.created)throw new Error('无法确认QQ出口的进程身份');settings.egress.process={pid:process.pid,created:process.created,generation:ctx.generation,online:false,counted:false}}
   return{settings,result:undefined};
  });
 }

 async getLoginState(ctx:ProtocolContext):Promise<LoginSnapshot>{
  const s=await this.request(ctx,'/QQLogin/CheckLoginStatus');
  if(s.isLogin&&s.coreReady){const info=await this.request(ctx,'/QQLogin/GetQQLoginInfo');const uin=String(info.uin||info.selfInfo?.uin||'');if(/^\d{5,20}$/.test(uin)&&(!ctx.expectedUin||ctx.expectedUin===uin)&&this.savedIdentities.get(ctx.botId)!==uin){await atomicJson(path.join(ctx.root,'qq/identity.json'),{uin});this.savedIdentities.set(ctx.botId,uin)}return{state:'online',uin}}
  if(s.restartRequested===true)return{state:'starting',restartRequested:true,message:'QQ登录服务等待协议托管器恢复'};
  // The native quick login can race network readiness. Once per process, retry
  // the saved account after QR readiness; explicit QR refresh never uses this.
  if(s.loginPhase==='waiting_qrcode')try{const manifest=JSON.parse(await readFile(path.join(ctx.root,'napcat-platform.json'),'utf8'));const p=await this.host.inspect(ctx.botId,'protocol');const pKey=p?`${p.pid}:${p.created}`:'';if(manifest.resume&&p&&this.resumeAttempts.get(ctx.botId)!==pKey){this.resumeAttempts.set(ctx.botId,pKey);const saved=JSON.parse(await readFile(path.join(ctx.root,'qq/identity.json'),'utf8'));if(/^\d{5,20}$/.test(String(saved.uin))&&(!ctx.expectedUin||ctx.expectedUin===String(saved.uin))){const list=await this.request(ctx,'/QQLogin/GetQuickLoginList');if(hasQuickLoginUin(list,String(saved.uin))){await this.request(ctx,'/QQLogin/SetQuickLogin',{uin:String(saved.uin)});return{state:'authenticating',message:'正在恢复已保存的QQ会话'};}}}}catch{/* No retry loop; QR remains available to the user. */}
  if(s.loginError){const message=typeof s.loginError==='string'?s.loginError:'QQ需要额外验证';if(/过期|expired/i.test(message))return{state:'expired',message};if(/登录失败|failed|无法重复登录/i.test(message))return{state:'failed',message};return{state:'verification_required',message}}
  // Core starts offline and may retain that flag while a new QR is generated.
  // Only a terminal phase (or legacy response without progress) is a failure.
  const progressing=['generating_qrcode','waiting_qrcode','qrcode_scanned','initializing','reconnecting'].includes(s.loginPhase);
  if(s.loginPhase==='offline'||(s.isOffline&&!progressing))return{state:'failed',message:'QQ已掉线'};
  // Native status may retain the previous QR URL through reconnect/generation.
  // Neither phase proves a new human login requirement.
  if(s.loginPhase==='reconnecting'||s.loginPhase==='generating_qrcode')return{state:'starting'};
  const state=s.qrLoginAccepted||s.loginPhase==='initializing'||s.isLogin?'authenticating':s.loginPhase==='qrcode_scanned'?'waiting_confirm':s.qrcodeurl?'waiting_scan':'starting';
  return{state,qr:s.qrcodeurl||undefined}
 }
 async cancelLogin(ctx:ProtocolContext){const s=await this.settings(ctx);if(!s.launcher)throw new Error('外部NapCat实例不受进程管理；无法保证撤销二维码，请管理员配置launcher');await this.stop(ctx.botId)}
 async queryIdentity(ctx:ProtocolContext){const s=await this.getLoginState(ctx);return s.state==='online'?s.uin||null:null}
 getCapabilities(){return protocolCapabilities('napcat')}
 async getHealth(ctx:ProtocolContext):Promise<Health>{
  const p=await this.host.inspect(ctx.botId,'protocol');
  try{
   const s=await this.getLoginState(ctx);
   let egress,restart=false;
   const record=p&&await this.host.record(ctx.botId,'protocol');
   if(record?.pid===p?.pid&&record?.created){
    const pid=record.pid,created=record.created;
    await withNapcatSettings(path.join(this.settingsRoot,`${ctx.botId}.json`),async settings=>{
     if(!settings)throw new Error('NapCat配置不存在');
     if(settings.egress){
      const current=await this.host.record(ctx.botId,'protocol');
      if(current?.pid===pid&&current?.created===created){
       settings.egress=observeEgress(settings.egress,{pid,created,generation:ctx.generation},s.state==='online',s.restartRequested===true||s.state==='failed'&&s.message==='QQ已掉线');
       egress={route:settings.egress.route,switches:settings.egress.switches,failures:settings.egress.failures,pending:settings.egress.pending};
       restart=settings.egress.pending&&s.state==='failed'&&s.message==='QQ已掉线';
      }
     }
     return{settings,result:undefined};
    });
   }
   return{alive:!!p,ready:!!p&&!s.restartRequested&&!restart,online:!!p&&s.state==='online',pid:p?.pid,rssBytes:p?.rssBytes,memoryPolicy:p?.memoryPolicy,mode:'real',loginState:s.state,detail:s.message,metrics:{...(egress?{egress}:{}),...(s.restartRequested||restart?{restartRequested:true}:{})}};
  }catch(e){return{alive:!!p,ready:false,online:false,pid:p?.pid,rssBytes:p?.rssBytes,memoryPolicy:p?.memoryPolicy,mode:'real',detail:(e as Error).message}}
 }

 async stop(id:string){this.credentials.delete(id);this.resumeAttempts.delete(id);this.savedIdentities.delete(id);await this.host.stop(id,'protocol')}
}
