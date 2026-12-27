// Real sidebar + settings workspace. Loopback fixture data only; no live backend.
import assert from 'node:assert/strict';
import { appSelectOption, openAppSelect, selectAppOption } from './fixtures/app-select.mjs';
import { createServer } from 'node:http';
import { createRequire } from 'node:module';
import { readFile, mkdir } from 'node:fs/promises';
import { build } from 'esbuild';
import postcss from 'postcss';
import tailwindcss from 'tailwindcss';
const require = createRequire(import.meta.url);
const { chromium } = require(process.env.VRCFORGE_PLAYWRIGHT_PATH || 'playwright');
const bundle = await build({ stdin: { resolveDir: process.cwd(), loader: 'tsx', contents: `
import React, { useState } from 'react';
import { createRoot } from 'react-dom/client';
import i18n from 'i18next';
import { initReactI18next } from 'react-i18next';
import en from './src/locales/en-US.json';
import zh from './src/locales/zh-CN.json';
import tw from './src/locales/zh-TW.json';
import ja from './src/locales/ja-JP.json';
import { ContextUsageMeter } from './src/components/chat/composer';
import { UsageSummary } from './src/components/chat/usage-summary';
import { AppSidebar } from './src/components/sidebar/app-sidebar';
import { useSettingsNavigation } from './src/hooks/use-settings-navigation';
import { ModelsSettingsSection } from './src/features/providers/models-settings-section';
import { SettingsWorkspace } from './src/components/settings/settings-workspace';
import { DEFAULT_THEME_CUSTOMIZATION } from './src/lib/theme-customization';
import { loadInputPredictionModels, persistInputPredictionModels } from './src/lib/app-preferences';
import { SETTINGS_SEARCH_ENTRIES, searchSettings } from './src/lib/settings-search';
i18n.use(initReactI18next).init({lng:'en-US', resources:{'en-US':{translation:en},'zh-CN':{translation:zh},'zh-TW':{translation:tw},'ja-JP':{translation:ja}},interpolation:{escapeValue:false}});
window.mutations = 0;
const mutate = () => { window.mutations++; };
const props = {
 endpoint:location.origin, developerOptionsEverEnabled:false, savingAdvancedSettings:false,
 backgroundGoalNotificationsEnabled:false, selectedProjectPath:'',
 onBackgroundGoalNotificationsChange:mutate, onRestartOnboarding:mutate, onDeveloperOptionsChange:mutate,
 general:{currentLanguage:'en-US',themeCustomization:DEFAULT_THEME_CUSTOMIZATION,onLocaleChange:mutate,onThemeCustomizationChange:mutate,onResetThemeCustomization:mutate},
 chat:{runningEnterAction:'queue',onInputPredictionChange:mutate,onRunningEnterActionChange:mutate},
 permissions:{permission:null,loading:false,onSwitchMode:mutate,onRemoveDesktopApp:mutate},
 developer:{compactDebugEntries:[]},
 diagnostics:{diagnosticsStatus:null,diagnosticsMessage:'',loadingDiagnostics:false,exportingSupportBundle:false,onSetLogLevel:mutate,onOpenLogsFolder:mutate,onCreateSupportBundle:mutate},
 connectors:{connectorStatus:null,loadingConnectors:false,connectorMessage:'',onLoadConnectors:mutate,onRunConnectorAction:mutate,onUpdateGatewaySettings:mutate,onCopyConnectorText:mutate},
 storage:{status:null,loading:false,isDesktop:false,limitInput:'0',onLimitInputChange:mutate,onSaveLimit:mutate,onOpenFolder:mutate,onPickDirectory:mutate,onDeleteSelected:mutate,onRelocate:mutate},
 instructions:{agentNotes:'fixture-private-notes',agentNotesLoaded:true,agentNotesPath:'',notesMessage:'',savingNotes:false,onSaveNotes:mutate,onAgentNotesChange:mutate},
};
function Fixture() {
 const [chat,setChat] = useState(false);
 const [developer,setDeveloper] = useState(false);
 const {activeSettingsSection:section,settingsSearchSelection:selection,openSettingsSection,selectSettingsSearchResult:select} =
   useSettingsNavigation({activeView:chat?'chat':'settings',openSettings:()=>setChat(false)});
 const [collapsed, setCollapsed] = useState(false);
 const [apiProvider,setApiProvider] = useState('chatgpt');
 const [running,setRunning] = useState(false);
 const [model,setModel] = useState("a-model");
 const [predictionModels,setPredictionModels] = useState(loadInputPredictionModels);
 const [visionProvider,setVisionProvider] = useState('');
 const visionEnabled = false;
 window.fixture = {select, setModel, setRunning, setDeveloper, setCollapsed, apiProvider, setApiProvider, visionProvider, setVisionProvider, visionEnabled, language:code=>i18n.changeLanguage(code), entries:SETTINGS_SEARCH_ENTRIES,
  search:query=>searchSettings(query,key=>i18n.t(key),developer), label:key=>i18n.t(key), loadInputPredictionModels};
 if(chat) return <><ContextUsageMeter onOpenUsage={()=>openSettingsSection('usage')}/>
  <UsageSummary onOpenUsage={()=>openSettingsSection('usage')}/></>;
 return <div style={{display:'grid',gridTemplateColumns:(collapsed?'56px':'260px')+' minmax(0,1fr)',height:'100vh'}}>
 <AppSidebar collapsed={collapsed} activeView='settings' activeSettingsSection={section} developerOptionsEnabled={developer}
  projectItems={[]} chatSidebar={{temporaryChats:[],testChats:[],projectChatsByPath:new Map()}}
  onOpenSettingsSection={openSettingsSection} onSelectSettingsSearchResult={select} onBackFromSettings={()=>setChat(true)} />
 <SettingsWorkspace {...props} runtimeConnected={running} activeSection={section} developerOptionsEnabled={developer}
  searchSelection={selection} onSectionChange={openSettingsSection} apiProvider={apiProvider}
  renderModels={navigation=><ModelsSettingsSection {...navigation} endpoint={location.origin}
   runtimeConnected={running} developerOptionsEnabled={developer} chatRunSending={running} editor={{
    apiConnectionSaved:apiProvider === 'openai', runtimeLocked:running, contextWindow:[],
    api:{provider:apiProvider,gateway:{mode:'default',headers:[]}, apiKey:'fixture-secret-value',baseUrl:'',apiType:'openai',keySaved:false,saving:false,
      loadingModels:false,modelsError:'',testingProvider:'',providerTestMessage:'',
      models:[{id:'a-model'},{id:'b-model'}], model, thinkingLevel:"high",
      reasoningVariants:{variants:[{key:'high',displayKey:'provider.reasoning_high'},{key:'low',displayKey:'provider.reasoning_low'}]},
      onLoadModels:mutate,onTestProvider:mutate,onProviderChange:mutate,onApiKeyChange:mutate,
      onBaseUrlChange:mutate,onProtocolAutoNegotiationChange:mutate,onApiTypeChange:mutate,
      onModelChange:model=>{window.pickedModel=model;setModel(model);},onThinkingLevelChange:effort=>{window.pickedEffort=effort;},
      onSubmit:e=>{e.preventDefault();window.savedSelection=true;}},
    oauth:{apiProvider,apiModel:model,savingApiConfig:false,testingProvider:'',providerTestMessage:'',providerTestPassed:false,
      onTestProvider:mutate,onProviderConfigChanged:mutate},
    vision:{provider:visionProvider,gateway:{mode:'default',headers:[]}, enabled:visionEnabled,apiKey:'',baseUrl:'',model:'',saving:false,
      onProviderChange:mutate,onApiKeyChange:mutate,onBaseUrlChange:mutate,onModelChange:mutate,
      onEnabledChange:mutate,onSubmit:mutate,onClear:mutate},
    prediction:{effectiveInputPredictionModel:"",inputPredictionReasoningEffort:"",inputPredictionApiType:"auto",
      inputPredictionProvider:apiProvider,inputPredictionModel:predictionModels[apiProvider] || "",
      inputPredictionModelOptions:apiProvider === "custom" ? [] : [{id:'api-fast',label:'API Fast'}],
      onInputPredictionReasoningChange:mutate,
      onSaveInputPredictionModel:model=>{
        const next = {...predictionModels,[apiProvider]:model};
        setPredictionModels(next);
        persistInputPredictionModels(next);
      }},
   }}/>} />
 </div>;
}
createRoot(document.getElementById('root')).render(<Fixture/>);
`}, bundle:true,write:false,format:'esm',jsx:'automatic',define:{'process.env.NODE_ENV':'"test"'}});
const css = await postcss([tailwindcss]).process('@tailwind base;\n@tailwind components;\n@tailwind utilities;', {from:'src/styles.css'});
const appStyles = await readFile('src/theme.css','utf8') + '\n' + await readFile('src/components/settings/usage.css','utf8');
const writes=[];
const server=createServer((req,res)=>{
 if(req.method !== 'GET') writes.push(req.url);
 if(req.url==='/fixture.js'){res.setHeader('Content-Type','text/javascript');res.end(bundle.outputFiles[0].text);}
 else if(req.url==='/'){res.setHeader('Content-Type','text/html');res.end('<!doctype html><style>'+appStyles+'\n'+css.css+'</style><div id="root"></div><script type="module" src="/fixture.js"></script>');}
 else if(req.url==='/api/app/settings/usage'){res.setHeader('Content-Type','application/json');res.end(JSON.stringify({today:'2024-03-01',longestMs:null,buckets:[]}));}
 else if(req.url==='/api/chatgpt/status'){res.setHeader('Content-Type','application/json');res.end(JSON.stringify({accounts:[{id:'fixture',label:'Fixture',connected:true}],activeAccountId:'fixture',activeModel:'a-model',activeThinkingLevel:'high'}));}
 else if(req.url==='/api/chatgpt/models'){res.setHeader('Content-Type','application/json');res.end(JSON.stringify({models:['a-model','b-model'].map(id=>({id,name:id,supportedReasoningLevels:[{effort:'low'},{effort:'high'}]}))}));}
 else if(req.url==='/api/chatgpt/activate'){res.setHeader('Content-Type','application/json');res.end('{"ok":true}');}
 else if(req.url==='/api/app/chat/input-prediction/validate'){
  let raw = ""; req.on("data", chunk => raw += chunk);
  req.on("end", () => {
   const {model}=JSON.parse(raw);
   res.setHeader("Content-Type","application/json");
   if (model === "incompatible-model") {
    res.statusCode=400;
    res.end(JSON.stringify({detail:{schema:"vrcforge.runtime_error.v1",code:"prediction_model_incompatible",message:"This model does not support the saved protocol."}}));
   } else res.end(JSON.stringify({model}));
  });
 }
 else if(req.url?.includes('telegram')){res.setHeader('Content-Type','application/json');res.end(JSON.stringify({configured:false,enabled:false,state:'disabled',ownerId:0,projects:[],proxyMode:'environment'}));}
 else if(req.url?.includes('data-root')){res.setHeader('Content-Type','application/json');res.end(JSON.stringify({path:'/fixture',writable:true,inProgramFiles:false,migrated:false}));}
 else {res.statusCode=404;res.end('{}');}
});
await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
let browser;
try {
 browser=await chromium.launch({headless:true,channel:process.env.VRCFORGE_BROWSER_CHANNEL||'msedge'});
 const page=await browser.newPage({viewport:{width:1280,height:900},deviceScaleFactor:1.5}); const errors=[];
 page.on('pageerror',e=>{errors.push(e.message);console.error(e.message);});
 await page.goto('http://127.0.0.1:'+server.address().port);
 const input=page.getByRole('searchbox'); await input.waitFor();
 const normalNav=page.locator('aside').getByRole('button',{name:'General',exact:true});
 assert.ok(await normalNav.isVisible());
 const preferences=page.getByRole('navigation',{name:'Preferences'});
 const agent=page.getByRole('navigation',{name:'Agent',exact:true});
 const application=page.getByRole('navigation',{name:'Application'});
 await checkUsage(page, application, input);
 await preferences.getByRole('button',{name:'Chat',exact:true}).click();
 assert.equal(await page.getByRole('heading',{name:'Chat',exact:true}).count(),1);
 assert.equal(await page.locator('[data-settings-panel="enter"]').count(),1);
 await preferences.getByRole('button',{name:'Notifications',exact:true}).click();
 assert.equal(await page.locator('[data-settings-panel="sounds"]').count(),1);
 await application.getByRole('button',{name:'About & Support',exact:true}).click();
 assert.equal(await page.locator('[data-settings-panel="diagnostics"]').count(),1);
 assert.equal(await page.locator('[data-settings-panel="developer-toggle"]').count(),1);
 await agent.getByRole('button',{name:'MCP',exact:true}).click();
 assert.equal(await page.getByRole('tab',{name:'Server',exact:true}).getAttribute('aria-selected'),'true');
 assert.ok(await page.locator('[data-onboarding-external="gateway"]').isVisible());
 await page.getByRole('tab',{name:'Client',exact:true}).click();
 assert.ok(await page.getByRole('heading',{name:'MCP servers',exact:true}).isVisible());
 await page.getByRole('tab',{name:'Client',exact:true}).press('ArrowLeft');
 assert.ok(await page.locator('[data-onboarding-external="gateway"]').isVisible());
 const targetAgent=page.getByRole('combobox',{name:'Target Agent'});
 const install=page.getByRole('button',{name:'Install MCP config',exact:true});
 const targetBox=await targetAgent.boundingBox();
 const installBox=await install.boundingBox();
 assert.equal(targetBox.y,installBox.y,'connector select and install control share a top edge');
 assert.equal(targetBox.height,installBox.height,'connector select and install control share a height');
 assert.equal(await targetAgent.evaluate(element=>getComputedStyle(element).alignItems),'center');
 await targetAgent.press('Space');
 await page.getByRole('option',{name:'Codex App',exact:true}).waitFor();
 await page.keyboard.press('ArrowDown');
 await page.keyboard.press('Enter');
 assert.equal(await targetAgent.getAttribute('value'),'codexApp');
 await selectAppOption(targetAgent, 'deepseekHarness');
 if(process.env.VRCFORGE_SCREENSHOT_DIR){
  await mkdir(process.env.VRCFORGE_SCREENSHOT_DIR,{recursive:true});
  await page.screenshot({path:process.env.VRCFORGE_SCREENSHOT_DIR+'/settings-connectors-wide.png'});
 }
 await page.setViewportSize({width:580,height:820});
 assert.ok((await install.boundingBox()).y>(await targetAgent.boundingBox()).y,'install wraps under the select in narrow content');
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
 if(process.env.VRCFORGE_SCREENSHOT_DIR) await page.screenshot({path:process.env.VRCFORGE_SCREENSHOT_DIR+'/settings-connectors-narrow.png'});
 await page.evaluate(()=>window.fixture.setCollapsed(true));
 await preferences.getByRole('button',{name:'General',exact:true}).click();
 assert.equal(await preferences.getByRole('button',{name:'General',exact:true}).getAttribute('aria-current'),'page');
 await page.evaluate(()=>window.fixture.setCollapsed(false));
 await page.setViewportSize({width:1280,height:900});
 // A help-text term, without a matching section name, must locate the actual field.
 await input.fill('oldest eligible');
 const limitResult=page.locator('[data-settings-search-result="checkpoints:settings.checkpointArchiveLimit"]');
 await limitResult.waitFor(); await limitResult.click();
 await page.waitForFunction(()=>document.activeElement?.hasAttribute('data-settings-search-match'));
 assert.equal(await page.evaluate(()=>document.activeElement?.closest('[data-settings-panel]')?.getAttribute('data-settings-panel')),'checkpoints');
 assert.ok(await page.evaluate(()=>{const e=document.activeElement;const r=e.getBoundingClientRect();return r.top>=0&&r.bottom<=innerHeight;}));
 // Whitespace, empty state, clear and keyboard round trip.
 await input.fill('unmatched-qzx-813'); assert.match(await page.getByRole('status').innerText(),/No matching/);
 await input.press('Escape'); assert.ok(await normalNav.isVisible());
 await input.fill('   '); assert.ok(await normalNav.isVisible());
 await input.fill('language'); await input.press('ArrowDown');
 assert.ok(await page.evaluate(()=>document.activeElement?.hasAttribute('data-settings-search-result')));
 await page.keyboard.press('ArrowUp'); assert.equal(await input.evaluate(e=>e===document.activeElement),true);
 await input.press('Enter'); await page.waitForFunction(()=>document.activeElement?.closest('[data-settings-panel]')?.getAttribute('data-settings-panel')==='language');
 await page.getByRole('button',{name:'Clear search',exact:true}).click(); assert.ok(await normalNav.isVisible());
 // Local values never participate in the index; hidden developer entries cannot leak.
 assert.deepEqual(await page.evaluate(()=>window.fixture.search('fixture-secret-value')),[]);
 assert.deepEqual(await page.evaluate(()=>window.fixture.search('fixture-private-notes')),[]);
 for(const query of ['settings.logIdentityMapping','settings.compactDebugTitle']) {
  await input.fill(await page.evaluate(key=>window.fixture.label(key),query));
  assert.equal(await page.locator('[data-settings-search-result^="computer-use:"], [data-settings-search-result^="identity:"], [data-settings-search-result^="compaction:"]').count(),0);
 }
 await page.evaluate(()=>window.fixture.setDeveloper(true));
 await input.fill(await page.evaluate(()=>window.fixture.label('settings.logIdentityMapping')));
 await page.locator('[data-settings-search-result="identity:settings.logIdentityMapping"]').click();
 await page.waitForFunction(()=>document.activeElement?.closest('[data-settings-panel]')?.getAttribute('data-settings-panel')==='identity');
 const details=page.locator('[data-settings-panel="identity"], [data-settings-panel="compaction"]');
 assert.equal(await details.count(),2);
 await page.evaluate(()=>window.fixture.setDeveloper(false));
 await page.locator('[data-vrcforge-about]').waitFor();
 assert.equal(await details.count(),0,'developer details must unmount when access is disabled');
 await page.locator('[data-settings-search-result^="computer-use:"]').waitFor({state:'hidden'});
 assert.equal(await page.locator('[data-settings-search-result^="computer-use:"]').count(),0);
 // Search switches presentation tabs, without selecting an account or changing provider configuration.
 async function selectResult(id) {
  await input.focus();
  await page.evaluate(id=>window.fixture.select(window.fixture.entries.find(entry=>entry.id===id)),id);
  await page.waitForFunction(id=>document.activeElement?.getAttribute('data-settings-search-match')===id,id);
 }
 await selectResult('api:provider.apiKey');
 assert.equal(await page.locator('#api-model-settings').isVisible(),true);
 assert.equal(await page.locator('#subscription-model-settings').isVisible(),false);
 assert.equal(await page.evaluate(()=>window.fixture.apiProvider),'chatgpt');
 await input.fill('');
 await agent.getByRole('button',{name:'Models',exact:true}).click();
 assert.equal(await page.locator('[data-settings-search-match]').count(),0,'ordinary model navigation must clear a search highlight');
 await selectResult('account:chatgptOAuth.model');
 assert.equal(await page.locator('#subscription-model-settings').isVisible(),true);
 assert.equal(await page.locator('#api-model-settings').isVisible(),false);
 await page.locator('[aria-controls="api-model-settings"]').click();
 await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
 assert.equal(await page.locator('#api-model-settings').isVisible(),true,'manual tabs remain usable after searching');
 await page.evaluate(()=>window.fixture.setApiProvider('openai'));
 await page.waitForFunction(()=>window.fixture.apiProvider==='openai');
 await selectResult('api:provider.apiKey');
 assert.equal(await page.evaluate(()=>document.activeElement?.textContent),await page.evaluate(()=>window.fixture.label('provider.apiKey')));
 await selectResult('vision:provider.apiKey');
 assert.equal(await page.locator('[data-settings-panel="vision"]').evaluate(element=>element.open),true,'vision search opens its disclosure');
 assert.equal(await page.evaluate(()=>window.fixture.visionEnabled),false,'search does not enable the vision profile');
 assert.equal(await page.evaluate(()=>document.activeElement?.getAttribute('data-settings-panel')),'vision','an unavailable vision field lands on its visible disclosure');
 await page.evaluate(()=>window.fixture.setVisionProvider('openai'));
 await page.waitForFunction(()=>window.fixture.visionProvider === 'openai');
 await selectResult('vision:provider.apiKey');
 assert.equal(await page.evaluate(()=>document.activeElement?.textContent),await page.evaluate(()=>window.fixture.label('provider.apiKey')));
 assert.equal(await page.evaluate(()=>window.fixture.visionEnabled),false,'a saved provider makes fields available while dedicated vision stays off');
 await selectResult('startup-animation:settings.startupAnimation');
 assert.equal(await page.locator('#settings-startup-animation-label').evaluate(element=>element===document.activeElement),true);
 // Every authored result has a visible landing panel in real settings; conditional controls land on their owning panel.
 const entries=await page.evaluate(()=>window.fixture.entries.filter(e=>!e.developerOnly));
 for(const entry of entries){
  await page.evaluate(entry=>window.fixture.select(entry),entry);
  await page.waitForFunction(entry=>{const e=document.activeElement;return e?.getAttribute('data-settings-search-match')===entry.id&&(e.getAttribute('data-settings-panel')===entry.panel||e.closest('[data-settings-panel]')?.getAttribute('data-settings-panel')===entry.panel)&&e.getClientRects().length>0;},entry,{timeout:3000}).catch(error=>{throw new Error(entry.id+': '+error.message);});
 }
 // Field-level Telegram navigation opens the closed disclosure without connecting.
 await input.fill('Bot token'); await page.locator('[data-settings-search-result="telegram:settings.telegramBotToken"]').click();
 await page.waitForFunction(()=>document.activeElement?.textContent==='Bot token');
 assert.equal(await page.locator('[data-settings-panel="telegram"]').evaluate(e=>e.open),true);
 // All four locale resources work in the same real sidebar.
 for(const locale of ['zh-CN','zh-TW','ja-JP','en-US']){
  await page.evaluate(code=>window.fixture.language(code),locale);
  await input.fill('');
  for(const key of ['settings.navPersonal','settings.navAgent','settings.navApplication']){
   const groupLabel=await page.evaluate(key=>window.fixture.label(key),key);
   assert.notEqual(groupLabel,key);
   assert.ok(await page.getByRole('navigation',{name:groupLabel,exact:true}).isVisible());
  }
  const label=await page.evaluate(()=>window.fixture.label('settings.language'));
  await input.fill(label); assert.equal(await page.locator('[data-settings-search-result="language:settings.language"]').count(),1);
 }
 await page.evaluate(()=>window.fixture.language('zh-CN')); await input.fill('');
 if(process.env.VRCFORGE_SCREENSHOT_DIR){
  await mkdir(process.env.VRCFORGE_SCREENSHOT_DIR,{recursive:true});
  await page.screenshot({path:process.env.VRCFORGE_SCREENSHOT_DIR+'/settings-search-idle.png'});
  await input.fill('记忆');
  await page.locator('[data-settings-search-result="memory:settings.crossSessionMemory"]').click();
  await page.waitForFunction(()=>document.activeElement?.getAttribute('data-settings-search-match')==='memory:settings.crossSessionMemory');
  await page.screenshot({path:process.env.VRCFORGE_SCREENSHOT_DIR+'/settings-search-results.png'});
 }
 await page.setViewportSize({width:900,height:800});
 assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth),false);
 assert.equal(await page.evaluate(()=>window.mutations),0,'search must not activate a setting or command');
 assert.deepEqual(writes,[],'search must not send a mutating request');
 // A live turn keeps credential edits locked and allows the next model selection in both provider panels.
 await page.evaluate(()=>{window.fixture.setRunning(true);window.fixture.setApiProvider('chatgpt');window.fixture.select(window.fixture.entries.find(e=>e.id==='account:chatgptOAuth.model'));});
 const model=page.locator('[data-chatgpt-model-select]');
 await appSelectOption(await openAppSelect(model), 'b-model').waitFor();
 await model.press('Escape');
 const completionPanel = page.locator('[data-settings-panel="input-prediction-model"]');
 assert.equal(await completionPanel.evaluate(panel=>panel.previousElementSibling?.getAttribute('data-settings-panel')),'vision');
 await selectResult('input-prediction-model:settings.inputPredictionModel');
 const completionModel=completionPanel.locator('#settings-input-prediction-model[role=combobox]');
 const saveCompletion=completionPanel.locator('button').filter({hasText:await page.evaluate(()=>window.fixture.label('common.save'))});
 await appSelectOption(await openAppSelect(completionModel), 'b-model').waitFor();
 await completionModel.press('Escape');
 assert.equal(await completionModel.getAttribute('value'),'','completion follows the main model by default');
 await selectAppOption(completionModel, 'b-model');
 assert.equal(await model.getAttribute('value'),'a-model','completion selection does not change the main model');
 assert.deepEqual(await page.evaluate(()=>window.fixture.loadInputPredictionModels()),{},'selection remains a draft before server validation');
 await saveCompletion.click();
 await page.waitForFunction(()=>window.fixture.loadInputPredictionModels().chatgpt==='b-model');
 assert.deepEqual(await page.evaluate(()=>window.fixture.loadInputPredictionModels()),{chatgpt:'b-model'});
 await page.locator('[aria-controls="api-model-settings"]').click();
 assert.equal(await completionModel.getAttribute('value'),'b-model','completion panel is shared between provider tabs');
 await page.locator('[aria-controls="subscription-model-settings"]').click();
 await selectAppOption(model, 'b-model');
 await selectAppOption(page.locator('[data-chatgpt-reasoning-select]'), 'high');
 const activate=page.getByRole('button',{name:await page.evaluate(()=>window.fixture.label('chatgptOAuth.activate')),exact:true});
 assert.ok(await activate.isEnabled());
 assert.ok(await page.getByRole('button',{name:await page.evaluate(()=>window.fixture.label('chatgptOAuth.logout')),exact:true}).isDisabled());
 const submitted=page.waitForRequest(req=>req.url().endsWith('/api/chatgpt/activate'));
 await activate.click();
 const activated=await submitted;
 assert.equal(activated.postDataJSON().model,'b-model');
 assert.equal(activated.postDataJSON().thinking_level,'high');
 await page.evaluate(()=>{window.fixture.setApiProvider('openai');window.fixture.select(window.fixture.entries.find(e=>e.id==='api:provider.model'));});
 const api=page.locator('[data-settings-panel="api"]');
 assert.equal(await completionModel.getAttribute('value'),'','a different provider defaults to its own main model');
 await selectAppOption(completionModel, 'api-fast');
 await saveCompletion.click();
 await page.waitForFunction(()=>window.fixture.loadInputPredictionModels().openai==='api-fast');
 assert.deepEqual(await page.evaluate(()=>window.fixture.loadInputPredictionModels()),{chatgpt:'b-model',openai:'api-fast'});
 await selectAppOption(completionModel, '');
 await saveCompletion.click();
 await page.waitForFunction(()=>!window.fixture.loadInputPredictionModels().openai);
 assert.deepEqual(await page.evaluate(()=>window.fixture.loadInputPredictionModels()),{chatgpt:'b-model'});
 await selectAppOption(api.locator('[data-onboarding-provider="model"]').getByRole('combobox'), 'b-model');
 await selectAppOption(api.getByRole('combobox',{name:await page.evaluate(()=>window.fixture.label('provider.reasoningEffort'))}), 'low');
 assert.ok(await api.locator('input[type=password]').isDisabled());
 assert.ok(await api.locator('[data-onboarding-provider="endpoint"] input').isDisabled());
 await api.locator('button[type="submit"]').click();
 assert.deepEqual(await page.evaluate(()=>[window.pickedModel,window.pickedEffort,window.savedSelection]),['b-model','low',true]);
 await page.evaluate(()=>{window.fixture.setApiProvider('custom');window.fixture.setModel('');window.fixture.select(window.fixture.entries.find(e=>e.id==='api:provider.model'));});
 assert.ok(await api.locator('input[type=password]').isEnabled());
 assert.ok(await api.locator('[data-onboarding-provider="endpoint"] input').isEnabled());
 const manualCompletionModel=completionPanel.locator('input');
 assert.equal(await manualCompletionModel.inputValue(),'');
 await manualCompletionModel.fill('local-model-id');
 await saveCompletion.click();
 await page.waitForFunction(()=>window.fixture.loadInputPredictionModels().custom==='local-model-id');
 assert.deepEqual(await page.evaluate(()=>window.fixture.loadInputPredictionModels()),{chatgpt:'b-model',custom:'local-model-id'});
 await manualCompletionModel.fill('incompatible-model');
 await saveCompletion.click();
 await completionPanel.getByRole('alert').filter({hasText:'does not support the saved protocol'}).waitFor();
 assert.deepEqual(await page.evaluate(()=>window.fixture.loadInputPredictionModels()),{chatgpt:'b-model',custom:'local-model-id'});
 assert.ok(await api.locator('button[type="submit"]').isDisabled());
 await api.getByText(await page.evaluate(()=>window.fixture.label('provider.chooseModelToSave')),{exact:true}).waitFor();
 await api.locator('[data-onboarding-provider="model"] input[list]').fill('a-model');
 assert.ok(await api.locator('button[type="submit"]').isEnabled());
 assert.deepEqual(errors,[]);
 console.log('PASS real sidebar/settings: '+entries.length+' ordinary landing targets, subscription/API tabs, vision disclosure, startup animation, developer visibility, label/help search, keyboard, clear, no result, 4 locales, Telegram disclosure, no mutations');
} finally {await browser?.close();await new Promise(resolve=>server.close(resolve));}
async function checkUsage(page, application, input) {
 const nav = application.getByRole("button");
 assert.deepEqual((await nav.allTextContents()).slice(0,2), ["Usage","Storage"]);
 await nav.first().click();
 const panel = page.locator('[data-settings-panel="usage"]');
 const summary = panel.locator(".usage-summary strong");
 await panel.getByText("No usage recorded").waitFor();
 assert.deepEqual(await summary.allTextContents(),Array(5).fill("—"));
 const row = (date, totalTokens) => ({
   date, totalTokens, requests:1, model:"sample", inputTokens:totalTokens, outputTokens:0,
   cacheReadTokens:totalTokens/2, cacheComplete:true, missing:["reasoningTokens","cacheWriteTokens"]
 });
 const fixture = {today:"2024-03-01",longestMs:95000,buckets:[
   row("2023-12-30",4),row("2023-12-31",8),row("2024-01-01",10),row("2024-02-29",20),row("2024-03-01",30)
 ]};
 const route = "**/api/app/settings/usage";
 await page.route(route, r=>r.fulfill({json:fixture}));
 const general = page.getByRole("button",{name:"General",exact:true});
 for (const word of ["用量","Token","热力图","usage"]) {
   await general.click();
   await input.fill(word);
   await page.locator('[data-settings-search-result="usage:usage.activity"]').click();
   await summary.first().filter({hasText:/^72$/}).waitFor();
   await input.fill("");
 }
 assert.deepEqual(await summary.allTextContents(),["72","30","1 min 35 sec","3 days","2 days"]);
 await general.click();
 let releaseRefresh;
 const pending = new Promise(resolve => { releaseRefresh = resolve; });
 await page.route(route, async request => {
   await pending;
   await request.fulfill({status:503, json:{detail:"temporarily unavailable"}});
 }, {times:1});
 await nav.first().click();
 try {
   await panel.locator(".usage-grid").waitFor({timeout:3000});
   assert.equal(await summary.first().innerText(),"72");
 } finally { releaseRefresh(); }
 const retry = panel.getByRole("button",{name:/Retry/});
 await retry.waitFor();
 assert.equal(await summary.first().innerText(),"72");
 await retry.click();
 await page.locator('[data-settings-panel="usage"][aria-busy="false"]').waitFor();
 const cells = panel.locator("[data-day]");
 assert.equal(await cells.count(),366);
 const december = await panel.locator(".usage-months span").last().boundingBox();
 assert.equal(december.x,(await panel.locator('[data-day="2024-12-01"]').boundingBox()).x);
 const leap = panel.locator('[data-day="2024-02-29"]');
 await leap.hover();
 await panel.getByRole("tooltip").getByText(/20 tokens/).waitFor();
 await leap.click();
 const details = panel.locator("[data-usage-details]");
 assert.match(await details.innerText(),/Feb 29, 2024/);
 assert.match(await details.innerText(),/50%/);
 await leap.press("ArrowDown");
 assert.equal(await page.evaluate(()=>document.activeElement.dataset.day),"2024-03-01");
 await page.keyboard.press("Enter");
 for(const [label,total] of [["Last 7 days",50],["Last 30 days",50],["Last 90 days",72],["All time",72]]){
   await details.getByRole("button",{name:label}).click();
   assert.equal(await details.locator("dd").first().innerText(),String(total));
 }
 await panel.getByRole("button",{name:"Weekly"}).click();
 assert.equal(await cells.count(),53);
 await panel.locator('[data-day="2024-03-03"]').click();
 assert.equal(await details.locator("dd").first().innerText(),"50");
 await panel.getByRole("button",{name:"Cumulative"}).click();
 await cells.last().click();
 assert.equal(await details.locator("dd").first().innerText(),"72");
 await panel.getByRole("button",{name:"Previous year"}).click();
 await panel.getByRole("button",{name:"Daily"}).click();
 assert.equal(await cells.count(),365);
 const back = page.getByRole("button",{name:await page.evaluate(()=>window.fixture.label("settings.backToApp"))});
 await back.click();
 await page.locator("[data-context-meter]").click();
 await panel.waitFor();
 await back.click();
 await page.locator("[data-usage-summary] summary").click();
 await page.locator("[data-usage-summary] button").click();
 await panel.waitFor();
 await general.click();
 fixture.buckets = [{...row("2024-03-01",0), cacheComplete:false,missing:["cacheReadTokens"],cacheReadTokens:undefined}];
 await nav.first().click();
 await summary.first().filter({hasText:/^0$/}).waitFor();
 assert.deepEqual(await summary.allTextContents(),["0","0","1 min 35 sec","0 days","0 days"]);
 await panel.getByRole("button",{name:"Usage details"}).click();
 assert.equal(await details.locator("dd").nth(7).innerText(),"—");
 await general.click();
 fixture.buckets = [{...fixture.buckets[0],totalTokens:undefined,missing:["totalTokens"]}];
 await nav.first().click();
 await panel.getByText(/Records are incomplete/).waitFor();
 assert.equal(await summary.first().innerText(),"—");
 await general.click();
 await page.unroute(route);
 console.log("PASS usage navigation, chat links, search, leap year, date selection, ranges, weekly and cumulative totals, streaks, unknown and zero");
}
