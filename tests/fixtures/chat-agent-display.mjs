import assert from "node:assert/strict";

const sessionId = "fixture-session", clientTurnId = "turn-12";
const lines = Array.from({length: 29}, (_, i) => "Inspection paragraph " + i + ".").join("\n\n");
const settled = text => ({id:"reply", type:"agent", response:{ok:true, sessionId, clientTurnId,
  plan:{nextStep:"done", reply:text, publicMessages:[{id:"final",phase:"final_answer",text}]}}});
const task = {id:"worker", role:"llm_worker", displayName:"Inspector", parentSessionId:sessionId,
  parentClientTurnId:clientTurnId, childSessionId:"child", task:"Inspect the scene", revision:1,
  status:"running", events:[{event:"started", revision:1, timestamp:"2026-10-26T00:00:01Z"}]};
const uri = "vrcforge://scene-capture-preview/00000000-0000-4000-8000-000000000001?context=runtime%3Afixture-session&revision=1&store=" + "a".repeat(32);

export async function checkAgentDisplay(page, frames) {
  const main = page.locator("[data-chat-history-scroll]:not([data-vrcforge-subagent-conversation-scroll])");
  const show = data => page.evaluate(data => window.showActivity(data), data);
  const marker = "Inspection paragraph 5.";
  const paragraph = main.getByText(marker, {exact:true});
  await page.route("**/api/app/agent/runs/timeline?**", route => route.fulfill({json:{
    ok:true, run:{sessionId:"child", clientTurnId:"worker", turnId:"result",status:"completed"},
    events:[{id:"report",sequence:1,kind:"assistant",payload:{phase:"final_answer",authorRole:"model",
      summary:"Worker observations.\n\n".repeat(42)}}],hasMore:false,nextSequence:1,
  }}));
  for (const reading of [false,true]) {
    const mode = reading ? "reading" : "following";
    async function start(data) {
      await show(data);
      await frames();
      const initial = await main.evaluate(el=>({top:el.scrollTop, max:el.scrollHeight-el.clientHeight, pinned:document.getElementById("pinned").textContent}));
      console.log(data.key, initial);
      assert.ok(initial.max-initial.top <= 2 && initial.pinned==="true", data.key+" should open at the latest reply");
      await paragraph.waitFor({timeout:3000});
      if (reading) {
        const box = await main.boundingBox();
        await page.mouse.move(box.x + 150, box.y + 100);
        await page.mouse.wheel(0, Math.round((await paragraph.boundingBox()).y - box.y - 95));
        await page.waitForFunction(() => document.getElementById("pinned").textContent === "false");
        await frames();
        const y = (await paragraph.boundingBox()).y - box.y;
        assert.ok(y > 0 && y < box.height, mode+" starts with the same sentence on screen: "+y);
      }
    }
    async function track(name, change) {
      await main.evaluate((el, marker) => {
        window.trace = [];
        const sample = () => {
          const p = [...el.querySelectorAll("p")].find(p => p.textContent === marker);
          const y = p ? p.getBoundingClientRect().top - el.getBoundingClientRect().top : null;
          const max = el.scrollHeight - el.clientHeight;
          const rect = el.getBoundingClientRect();
          const last = [...el.querySelectorAll('[data-vrcforge-turn-card="turn-12"] :is([data-chat-live-reply], [data-vrcforge-final-reply]) p, [data-chat-question-dock], [data-question-answer-text] p')].at(-1);
          const bottom = last ? last.getBoundingClientRect().bottom - rect.bottom : null;
          window.trace.push({y, max, bottom, gap:max-el.scrollTop, pinned:document.getElementById("pinned").textContent === "true"});
          window.nextSample = requestAnimationFrame(sample);
        };
        sample();
      }, marker);
      await change();
      await frames(12);
      const trace = await page.evaluate(() => { cancelAnimationFrame(window.nextSample); return window.trace; });
      console.log(mode, name, JSON.stringify(trace.filter((s,i)=>!i || i===trace.length-1 || JSON.stringify(s)!==JSON.stringify(trace[i-1]))));
      const height = (await main.boundingBox()).height;
      // The estimated list height can lag behind the actual last line.
      assert.ok(trace.every(s => s.pinned !== reading && (reading
        ? s.y !== null && Math.abs(s.y-trace[0].y)<=2
        : s.bottom !== null && s.bottom <= 2 && s.bottom > -height)), mode+" "+name);
      if (!reading) assert.ok(Math.abs(trace.at(-1).gap)<=2, name+" settles at the bottom");
    }

    const key = "activity-"+mode;
    const worker = {...task,parentChatId:key};
    const completed = {...worker,status:"completed",revision:2,resultAvailable:true,result:{summary:"Done"}};
    const tool = {tool:"vrcforge_read_text_file",actionId:"read"};
    const timeline = [{id:"call",kind:"tool_call",sequence:1,payload:{...tool,status:"started"}}];
    const stream = (text, child=worker) => ({key,tasks:[child],runs:[{sessionId,clientTurnId,status:"running"}],
      turns:[{id:"live",type:"streaming",sessionId,clientTurnId,phase:"receiving_response",timeline,text}]});
    await start(stream(lines));
    const toolRow = main.locator('[data-chat-reading-id] button[data-activity-toggle]').last();
    const beforeReceipt = await toolRow.innerText({timeout:2000});
    const childRow = main.locator('[data-subagent-activity="worker"]');
    const beforeChild = await childRow.first().innerText({timeout:2000});
    await track("tool receipt", async () => {
      timeline.push({id:"receipt",kind:"tool_result",sequence:2,payload:{...tool,status:"ok",summary:"Read completed."}});
      await show(stream(lines));
    });
    assert.notEqual(await toolRow.innerText(),beforeReceipt,"the running tool indicator disappears");
    await track("child completed", () => show(stream(lines,completed)));
    assert.equal(await childRow.last().getAttribute("data-subagent-status"),"completed");
    assert.notEqual(await childRow.last().innerText(),beforeChild);
    const text = lines+"\n\nMore output.".repeat(5)+"\n\nLast streamed line.";
    await track("stream append", () => show(stream(text,completed)));
    assert.equal(await main.locator("[data-chat-live-reply]").getByText("Last streamed line.",{exact:true}).count(),1);
    const answer = settled(text+"\n\nFinal line.");
    answer.response.timeline = timeline;
    const final = {key,turns:[answer],tasks:[completed],runs:[{sessionId,clientTurnId,status:"completed"}]};
    await track("final reply", () => show(final));
    assert.equal(await main.locator("[data-vrcforge-final-reply]").getByText("Final line.", {exact:true}).count(),1);
    {
      await show({...final,panel:true});
      const child = page.locator("[data-vrcforge-subagent-conversation-scroll]");
      const report = child.locator("[data-vrcforge-final-reply] p").last();
      await report.waitFor({timeout:3000});
      await frames();
      await track("child selection and wheel", async () => {
        await report.selectText();
        const old = await child.evaluate(el=>el.scrollTop);
        await child.hover();
        await page.mouse.wheel(0,-170);
        await page.waitForFunction(old => document.querySelector("[data-vrcforge-subagent-conversation-scroll]").scrollTop < old,old,{timeout:3000});
        assert.match(await page.evaluate(()=>getSelection().toString()),/Worker observations/);
      });
    }

    const imageKey = "image-"+mode;
    const image = Promise.withResolvers();
    const respond = async route=>route.fulfill({json:await image.promise});
    await page.route("**/api/app/agent/resource-image", respond);
    await start({key:imageKey,image:true,turns:[settled("Scene preview.\n\n![Front]("+uri+")\n\n"+lines)]});
    const pngBase64 = await page.evaluate(() => {
      const canvas = document.createElement("canvas");
      canvas.height = 250;
      return canvas.toDataURL().split(",")[1];
    });
    await track("late image", async () => {
      image.resolve({uri,mimeType:"image/png",sha256:"a".repeat(64),pngBase64});
      await main.locator('img[alt="Front"]').waitFor({timeout:3000});
    });

    assert.ok((await main.locator('img[alt="Front"]').boundingBox()).height >= 250);
    await page.unroute("**/api/app/agent/resource-image", respond);
    const question = {questionId:"view",sessionId,originClientTurnId:clientTurnId,status:"pending",
      blocking:true,question:"Choose a view",options:[{id:"front",label:"Front view"}]};
    const prompt = {key:"question-"+mode,turns:[settled(lines)],questions:[question]};
    await start(prompt);
    assert.equal(await main.locator("[data-chat-question-dock]").count(),1);
    await track("question answered",()=>show({...prompt,questions:[{...question,status:"answered",selectedOptionId:"front"}],
      turns:[...prompt.turns,{type:"question_answer",id:"answer-view",questionId:"view",question:question.question,text:"Front view",selectedOptionId:"front"}]}));
    assert.equal(await main.locator("[data-chat-question-dock]").count(),0);
    assert.equal(await main.locator('[data-question-answer="view"] [data-question-answer-text]').innerText(),"Front view");
  }
  await checkPageReturn(page, main, frames);
}

async function checkPageReturn(page, main, frames) {
  const route = "**/api/app/chats?**";
  const reads = [];
  const response = async request => {
    const url = new URL(request.request().url());
    const id = url.searchParams.get("chatId");
    reads.push(JSON.parse(url.searchParams.get("before")));
    const items = Array.from({length:12}, (_,i) => {
      const turn = id+"-"+i;
      const item = settled(i===11 ? lines : ("Archived paragraph "+turn+".\n\n").repeat(8));
      item.id = "answer-"+turn;
      item.response.clientTurnId = turn;
      return item;
    });
    await request.fulfill({json:{ok:true,chats:[{id,sessionId,projectPath:"",items}]}});
  };
  await page.route(route,response);
  const open = async (id, revision) => {
    await page.evaluate(args=>window.paged(...args),[id,revision]);
    await main.locator('[data-conversation-item-id="answer-'+id+'-11"]').waitFor({timeout:3000});
    await frames(15);
  };
  await open("first");
  const phrase = main.getByText("Inspection paragraph 5.",{exact:true});
  const box = await main.boundingBox();
  await page.mouse.move(box.x+160,box.y+110);
  await page.mouse.wheel(0,Math.round((await phrase.boundingBox()).y-box.y-95));
  await frames();
  const y = (await phrase.boundingBox()).y-box.y;
  assert.ok(y>0 && y<box.height);
  // Warm return, then an updated history that requires an around request.
  for (const revision of ["1","2"]) {
    await open("second");
    assert.equal(await page.textContent("#pinned"),"true");
    await open("first",revision);
    const restored = await phrase.count() ? (await phrase.boundingBox()).y-box.y : null;
    console.log("page return", {revision,y,restored,cursor:reads.at(-1)});
    assert.ok(restored!==null && Math.abs(y-restored)<=2,"returning from an unloaded transcript restores the sentence");
  }
  assert.deepEqual(reads.at(-1),["first","answer-first-11","around"]);
  await page.unroute(route,response);
}
