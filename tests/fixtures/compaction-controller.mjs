import path from 'node:path';
import {fileURLToPath} from 'node:url';
import {build} from 'esbuild';
const root=path.resolve(path.dirname(fileURLToPath(import.meta.url)),'../..');
const bundled=await build({stdin:{resolveDir:root,contents:`
  export { useContextCompactionController } from './src/features/chat/turns/use-context-compaction-controller';
  export { buildChatHistory } from './src/lib/conversation-utils';
`},bundle:true,write:false,platform:'node',format:'esm',plugins:[{name:'local-controller-ports',setup(b){
 b.onResolve({filter:/^(react|react-i18next)$|^(?:\.\.\/)+lib\/api$/},a=>({path:a.path,namespace:'ports'}));
 b.onLoad({filter:/.*/,namespace:'ports'},a=>({contents:a.path==='react'?'export const useRef=x=>globalThis.__budgetHarness?.useRef?.(x) ?? {current:x};export const useState=x=>[x,()=>{}];export const createContext=x=>({value:x});':a.path==='react-i18next'?'export const useTranslation=()=>({t:k=>k,i18n:{language:"zh-CN"}});':'export const compactAgentHistory=(...args)=>globalThis.__budgetHarness.compact(...args);',loader:'js'}));
}}]});
export const {useContextCompactionController,buildChatHistory}=await import(`data:text/javascript;base64,${Buffer.from(bundled.outputFiles[0].contents).toString('base64')}`);
