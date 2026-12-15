import {execFile} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import {readFileSync} from 'node:fs';

const worker=fileURLToPath(new URL('./web_search.py',import.meta.url));
export const webSearchEnabled=()=>process.env.RSI_DIAGNOSIS_WEB_SEARCH==='1';
export const publicSearchTerms=Object.freeze(JSON.parse(readFileSync(new URL('./web-search-policy.json',import.meta.url),'utf8')).public_terms);

// Construct the transmitted string from policy literals in policy order.
// Verbatim tool arguments, private paths, numbers and IDs stay in the case journal.
export function canonicalPublicQuery(query,privateTerms=[]) {
  if (typeof query!=='string' || !query.trim() || query.length>512 || !/^[a-zA-Z0-9._ -]+$/.test(query)) return null;
  const lower=query.trim().toLowerCase();
  if(privateTerms.some(t=>typeof t==='string' && t.length>=4 && lower.includes(t.toLowerCase()))) return null;
  const words=new Set(lower.split(/ +/));
  const selected=publicSearchTerms.filter(t=>words.has(t));
  return words.size===selected.length ? selected.join(' ') : null;
}
export const publicQuery=(query,privateTerms)=>canonicalPublicQuery(query,privateTerms)!==null;

export async function searchWeb(query,{privateTerms=[],timeout=30000}={}) {
  const audit={query,at:new Date().toISOString(),provider:'factory_free_search',results:[]};
  const providerQuery=canonicalPublicQuery(query,privateTerms);
  if (!providerQuery) return {...audit,status:'rejected',error:'Use only public keywords listed in the search tool description.'};
  audit.provider_query=providerQuery;
  return new Promise(resolve=>{
    const python=process.env.RSI_DEEPAGENT_PYTHON || (process.platform==='win32'?'python':'python3');
    const child=execFile(python,[worker],{timeout,windowsHide:true,maxBuffer:256*1024},(error,stdout)=>{
      if(!error) {
        const line=stdout.split('\n').findLast(row=>row.startsWith('RSI_SEARCH '));
        if(line) {
          try {return resolve({...audit,...JSON.parse(line.slice(11))});} catch {}
        }
      }
      resolve({...audit,status:'unavailable',error:error?.killed?'Search request timed out.':'Search worker did not return a receipt.'});
    });
    child.stdin.on('error',()=>{});
    child.stdin.end(JSON.stringify({query:providerQuery}));
  });
}
