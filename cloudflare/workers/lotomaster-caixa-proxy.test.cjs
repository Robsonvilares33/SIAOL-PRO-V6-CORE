'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const source=fs.readFileSync(__filename.replace('.test.cjs','.js'),'utf8');
async function invoke(upstream) {
  let listener;
  const context=vm.createContext({URL,Headers,Request,Response,JSON,Set,fetch:async()=>upstream,caches:{default:{match:async()=>null,put:async()=>{}}},addEventListener:(_name,fn)=>{listener=fn;}});
  vm.runInContext(source,context);
  const request=new Request('https://worker.test/quina/123',{headers:{Origin:'https://lotomaster-public-v6.vercel.app'}});
  let response; listener({request,respondWith:promise=>{response=promise;},waitUntil(){}});
  return await response;
}
const upstream=(text=async()=>'{"numero":123}')=>({ok:true,status:200,headers:new Headers({'Content-Type':'application/json'}),text});
test('Worker não aceita/cacheia concurso CAIXA diferente do solicitado',async()=>{
 const response=await invoke(upstream(async()=>'{"numero":124}'));
 assert.equal(response.status,502);assert.equal((await response.json()).error,'caixa_contest_mismatch');
 assert.equal(response.headers.get('Access-Control-Allow-Origin'),'https://lotomaster-public-v6.vercel.app');
});
test('Worker converte falha ao ler body upstream em 502 com CORS',async()=>{
 const response=await invoke(upstream(async()=>{throw Error('stream failure');}));
 assert.equal(response.status,502);assert.equal((await response.json()).error,'caixa_body_read_error');
 assert.equal(response.headers.get('Access-Control-Allow-Origin'),'https://lotomaster-public-v6.vercel.app');
});

test('cache-hit applies CORS per-request across allowed and blocked origins',async()=>{
 const allowedA='https://lotomaster-public-v6.vercel.app';
 const allowedB='https://lotomaster-public-v6-i5km6c5vs-robsonvilares-projects.vercel.app';
 const cache=new Map();let fetchCount=0,listener;
 const context=vm.createContext({URL,Headers,Request,Response,JSON,Set,
  fetch:async()=>{fetchCount++;return upstream();},
  caches:{default:{match:async key=>cache.get(key.url)?.clone()||null,
   put:async(key,response)=>{cache.set(key.url,response.clone());}}},
  addEventListener:(_name,fn)=>{listener=fn;}});
 vm.runInContext(source,context);
 async function send(origin){
  const request=new Request('https://worker.test/quina/123',{headers:{Origin:origin}});
  let response;const pending=[];
  listener({request,respondWith:promise=>{response=promise;},waitUntil:promise=>pending.push(promise)});
  const result=await response;await Promise.all(pending);return result;
 }
 const a=await send(allowedA);
 assert.equal(a.status,200);assert.equal(a.headers.get('Access-Control-Allow-Origin'),allowedA);
 const b=await send(allowedB);
 assert.equal(b.status,200);assert.equal(b.headers.get('Access-Control-Allow-Origin'),allowedB);
 assert.equal(b.headers.get('Vary'),'Origin');
 const aAgain=await send(allowedA);
 assert.equal(aAgain.headers.get('Access-Control-Allow-Origin'),allowedA);
 const blocked=await send('https://attacker.invalid');
 assert.equal(blocked.status,403);assert.equal(blocked.headers.get('Access-Control-Allow-Origin'),null);
 assert.equal((await blocked.json()).error,'origin_not_allowed');
 assert.equal(fetchCount,1,'all allowed-origin repeats should use the shared origin-neutral cache');
 const stored=[...cache.values()][0];
 assert.equal(stored.headers.get('Access-Control-Allow-Origin'),null,'cache must not store an origin-specific CORS header');
});
