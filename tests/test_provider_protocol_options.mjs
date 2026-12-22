import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {transform} from 'esbuild';
const source=readFileSync('src/lib/provider-protocol-options.ts','utf8');
const {code}=await transform(source,{loader:'ts',format:'esm'});
const {supportedApiTypeOptions, protocolForModelChange, catalogReasoningOptions}=await import('data:text/javascript;base64,'+Buffer.from(code).toString('base64'));
assert.deepEqual(catalogReasoningOptions({reasoningEfforts:["low","high","max"],reasoningDisabledSupported:true}),["none","low","high","max"]);
assert.deepEqual(catalogReasoningOptions({reasoningEfforts:[]}),[]);
assert.equal(catalogReasoningOptions({}),undefined);
for(const model of ['deepseek-flash','deepseek-v4-flash','deepseek-v4-pro','proxy/Team-Model','unknown']) {
 const options=['auto','responses','messages','chat_completions'];
 assert.deepEqual(supportedApiTypeOptions('deepseek',model),options,model);
 for (const protocol of options) assert.equal(protocolForModelChange('deepseek',model,protocol),protocol);
}
assert.deepEqual(supportedApiTypeOptions('deepseek','deepseek-auto'),['auto']);
console.log('DeepSeek protocol selection preserves the configured model and protocol');

for (const [provider, options] of Object.entries({openai:["auto","responses","chat_completions"],anthropic:["auto","messages"],gemini:["auto","generate_content"],vertexai:["auto","generate_content"],custom:["auto","responses","chat_completions","messages","generate_content"],openrouter:["auto","chat_completions"],ollama:["auto","chat_completions"],chatgpt:["auto","responses"]})) assert.deepEqual(supportedApiTypeOptions(provider,"user-model"),options,provider);
