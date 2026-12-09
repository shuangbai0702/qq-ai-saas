import test from 'node:test';import assert from 'node:assert/strict';import {mkdtemp} from 'node:fs/promises';import path from 'node:path';
import {createApp} from '../apps/control-api/src/app.js';import {issueInvitation} from '../packages/shared/invitations.js';import {digest} from '../packages/shared/security.js';
const account=(email:string,inviteCode?:string)=>({email,inviteCode,name:'邀请测试',password:'invite-pass-123'});
test('registration requires and consumes a real invitation; login stays independent and never grants admin',async t=>{
 const {app,db}=await createApp({root:await mkdtemp(path.resolve('.local/invite-required-')),agent:false});t.after(()=>app.close());const register=(payload:any)=>app.inject({method:'POST',url:'/v1/auth/register',payload});
 assert.equal((await register(account('missing@test.invalid'))).statusCode,400);assert.equal((await register(account('invalid@test.invalid','made-up-code'))).statusCode,400);assert.equal((await db.query('SELECT * FROM users')).length,0);
 const {code}=await issueInvitation(db,null);const created=await register({...account('valid@test.invalid',code),is_admin:true});assert.equal(created.statusCode,200);assert.equal((await register(account('reuse@test.invalid',code))).statusCode,400);assert.equal((await db.query('SELECT is_admin FROM users'))[0].is_admin,false);assert.equal((await db.query('SELECT * FROM tenants')).length,1);assert.equal((await db.query('SELECT * FROM runtime_groups')).length,0,'registering an account does not allocate or start an AstrBot');
 assert.equal((await app.inject({method:'POST',url:'/v1/auth/login',payload:{email:'valid@test.invalid',password:'invite-pass-123'}})).statusCode,200);assert.equal((await app.inject({method:'POST',url:'/v1/admin/invitations',payload:{}})).statusCode,401);
});
test('only admins issue and revoke invitations; list never returns code or hash',async t=>{
 const {app,db}=await createApp({root:await mkdtemp(path.resolve('.local/invite-admin-')),agent:false});t.after(()=>app.close());const seed=await issueInvitation(db,null);const registered=await app.inject({method:'POST',url:'/v1/auth/register',payload:account('admin@test.invalid',seed.code)});const cookies={fish_session:registered.cookies[0].value};
 assert.equal((await app.inject({method:'POST',url:'/v1/admin/invitations',cookies,payload:{}})).statusCode,403);assert.equal((await app.inject({method:'GET',url:'/v1/admin/invitations',cookies})).statusCode,403);await db.query('UPDATE users SET is_admin=true WHERE id=$1',[registered.json().user.id]);
 const created=await app.inject({method:'POST',url:'/v1/admin/invitations',cookies,payload:{note:'首批体验'}});assert.equal(created.statusCode,201);const {code,invitation}=created.json();assert.match(code,/^FISH-/);const [stored]=await db.query('SELECT * FROM invitations WHERE id=$1',[invitation.id]);assert.equal(stored.code_hash,digest(code));assert.equal(stored.max_uses,1);assert.equal(stored.bot_limit,1);assert.equal(invitation.bot_limit,1);assert.equal('expires_at' in invitation,false);assert.ok(!JSON.stringify(stored).includes(code));
 const listed=await app.inject({method:'GET',url:'/v1/admin/invitations',cookies});assert.equal(listed.statusCode,200);assert.ok(!listed.body.includes(code));assert.ok(!listed.body.includes(stored.code_hash));assert.equal((await app.inject({method:'POST',url:'/v1/admin/invitations',cookies,payload:{maxUses:0}})).statusCode,400);for(const botLimit of [0,21,1.5])assert.equal((await app.inject({method:'POST',url:'/v1/admin/invitations',cookies,payload:{botLimit}})).statusCode,400);const special=await app.inject({method:'POST',url:'/v1/admin/invitations',cookies,payload:{botLimit:2}});assert.equal(special.statusCode,201);assert.equal(special.json().invitation.bot_limit,2);
 for(let i=0;i<2;i++)assert.equal((await app.inject({method:'DELETE',url:'/v1/admin/invitations/'+invitation.id,cookies})).statusCode,200);assert.equal((await app.inject({method:'POST',url:'/v1/auth/register',payload:account('revoked@test.invalid',code)})).statusCode,400);assert.equal((await db.query('SELECT used_count FROM invitations WHERE id=$1',[invitation.id]))[0].used_count,0);assert.ok(!(await db.query('SELECT detail FROM audit_events')).some(r=>JSON.stringify(r).includes(code)));
});
test('concurrent redemption cannot overuse a code; duplicate email rolls back consumption',async t=>{
 const {app,db}=await createApp({root:await mkdtemp(path.resolve('.local/invite-race-')),agent:false});t.after(()=>app.close());const {code,invitation}=await issueInvitation(db,null);const responses=await Promise.all(['one@test.invalid','two@test.invalid'].map(email=>app.inject({method:'POST',url:'/v1/auth/register',payload:account(email,code)})));assert.deepEqual(responses.map(r=>r.statusCode).sort(),[200,400]);const successful=responses.find(r=>r.statusCode===200)!.json();assert.equal((await db.query('SELECT used_count FROM invitations WHERE id=$1',[invitation.id]))[0].used_count,1);assert.equal((await db.query('SELECT * FROM invitation_redemptions')).length,1);assert.equal((await db.query('SELECT * FROM users')).length,1);
 const next=await issueInvitation(db,null);assert.equal((await app.inject({method:'POST',url:'/v1/auth/register',payload:account(successful.user.email,next.code)})).statusCode,409);assert.equal((await db.query('SELECT used_count FROM invitations WHERE id=$1',[next.invitation.id]))[0].used_count,0);assert.equal((await app.inject({method:'POST',url:'/v1/auth/register',payload:account('retry@test.invalid',next.code)})).statusCode,200);
});
test('permanent invitation migration preserves existing codes, uses, revocations and accounts',async()=>{
 const root=await mkdtemp(path.resolve('.local/invite-durable-'));let current=await createApp({root,agent:false});try{
  const expired=await issueInvitation(current.db,null),spent=await issueInvitation(current.db,null),revoked=await issueInvitation(current.db,null);
  const multi=await issueInvitation(current.db,null,{maxUses:2,botLimit:2});
  assert.equal((await current.app.inject({method:'POST',url:'/v1/auth/register',payload:account('spent@test.invalid',spent.code)})).statusCode,200);
  assert.equal((await current.app.inject({method:'POST',url:'/v1/auth/register',payload:account('first@test.invalid',multi.code)})).statusCode,200);
  await current.db.query('UPDATE invitations SET revoked_at=now() WHERE id=$1',[revoked.invitation.id]);
  const before=await current.db.query('SELECT * FROM invitations ORDER BY id');
  const redemptions=await current.db.query('SELECT * FROM invitation_redemptions ORDER BY user_id');
  const accounts=await current.db.query('SELECT * FROM users ORDER BY id');
  const tenants=await current.db.query('SELECT * FROM tenants ORDER BY id');
  // Restore the exact pre-025 invitation schema so restart runs the real migration.
  await current.db.transaction(async tx=>{
   await tx.query("ALTER TABLE invitations ADD COLUMN expires_at TIMESTAMPTZ NOT NULL DEFAULT (now()-interval '1 day')");
   await tx.query("UPDATE invitations SET expires_at=now()+interval '7 days' WHERE id=$1",[multi.invitation.id]);
   await tx.query("DELETE FROM schema_migrations WHERE version='025'");
  });
  await current.app.close();current=await createApp({root,agent:false});
  assert.deepEqual(await current.db.query('SELECT * FROM invitations ORDER BY id'),before);
  assert.deepEqual(await current.db.query('SELECT * FROM invitation_redemptions ORDER BY user_id'),redemptions);
  assert.deepEqual(await current.db.query('SELECT * FROM users ORDER BY id'),accounts);
  assert.deepEqual(await current.db.query('SELECT * FROM tenants ORDER BY id'),tenants);
  assert.equal((await current.app.inject({method:'POST',url:'/v1/auth/register',payload:account('expired@test.invalid',expired.code)})).statusCode,200);
  for(const [email,code] of [['reuse@test.invalid',spent.code],['revoked@test.invalid',revoked.code]])assert.equal((await current.app.inject({method:'POST',url:'/v1/auth/register',payload:account(email,code)})).statusCode,400);
  assert.equal((await current.app.inject({method:'POST',url:'/v1/auth/login',payload:{email:'first@test.invalid',password:'invite-pass-123'}})).statusCode,200);
  assert.equal((await current.app.inject({method:'POST',url:'/v1/auth/register',payload:account('second@test.invalid',multi.code)})).statusCode,200);
  assert.equal((await current.app.inject({method:'POST',url:'/v1/auth/register',payload:account('third@test.invalid',multi.code)})).statusCode,400);
  assert.equal((await current.db.query('SELECT used_count FROM invitations WHERE id=$1',[multi.invitation.id]))[0].used_count,2);
 }finally{await current.app.close()}
});
