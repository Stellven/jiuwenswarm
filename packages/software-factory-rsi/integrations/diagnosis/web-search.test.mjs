import assert from 'node:assert/strict';
import test from 'node:test';
import {canonicalPublicQuery,publicQuery,searchWeb} from './web-search.mjs';

test('Diagnosis rejects private case data before the public search worker starts',async()=>{
  const privateTerms=['wave2-ABC'];
  for(const query of ['labreq-d367af9f464085d58bca4332','output at /home/private/trace',
    'bench wave2-abc','read 100.95.174.50','contact me@example.org','localhost','Bearer token',
    'wave2 decode', 'llama.cpp 12.54', 'the unpublished internal architecture']) {
    const audit=await searchWeb(query,{privateTerms});
    assert.equal(audit.status,'rejected',query);
    assert.deepEqual(audit.results,[]);
    assert.ok(Date.parse(audit.at));
  }
  assert.ok(publicQuery('llama.cpp llama-bench warmup repetitions github'));
  assert.equal(canonicalPublicQuery('RePeTitions  LLAMA.CPP repetitions'),'llama.cpp repetitions');
});

test('live provider supplies a search receipt with usable public URLs',{skip:process.env.RSI_WEB_SEARCH_LIVE!=='1'},async()=>{
  const audit=await searchWeb('llama.cpp benchmark decode warmup model documentation');
  assert.equal(audit.status,'ok',JSON.stringify(audit));
  assert.ok(audit.results.length>0);
  assert.ok(audit.results.every(r=>r.title && /^https?:\/\//.test(r.url)));
  console.log(JSON.stringify(audit));
});
