// Executar da raiz com Node, Playwright e Chrome. Usa só a prévia local.
const assert = require("node:assert/strict");
const {pathToFileURL} = require("node:url");
const {resolve} = require("node:path");
const {chromium} = require("playwright");

(async () => {
 const browser = await chromium.launch({channel:"chrome", args:["--disable-gpu","--disable-crash-reporter"]});
 try {
  const page = await browser.newPage({viewport:{width:1366,height:820}});
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  page.setDefaultTimeout(4000);
  await page.goto(pathToFileURL(resolve("ui/index.html")).href);
  await page.waitForTimeout(800);
  await page.evaluate(async () => {
   $("#gs").classList.remove("on");
   SFXST.intro=false;
   G=[];
   for (const platform of ["PC","PS2","Xbox"]) {
    await DEMO.save_game({name:"Resident Evil 4", platform, description:"Edição para "+platform});
   }
   G.push({...G[0],id:"fora",n:"Oculto",owned:true,store:"steam"});
   OWN.show=true;
   S.sel=3;
   render();
   openSettings("lib");
  });
  await page.locator("#lown").uncheck();
  await page.evaluate(async () => {
   await OWN.saving;
   OWN.saving=null; // a nova janela não tem gravações anteriores
   localStorage.removeItem("neosd_owned");
   OWN.show=true;
   await loadPreferences();
   tab("lib");
  });
  assert.deepEqual(await page.evaluate(() => [OWN.show,S.sel,new Set(G.map(g=>g.id)).size]),[false,0,4]);
  assert.equal(await page.locator("#grid .card").count(),3);
  assert.equal(await page.locator("#list .li").count(),3);
  assert.deepEqual(await page.locator("#grid .edition").allTextContents(),["PC","PS2","Xbox"]);
  await page.waitForSelector("#v-lib.on .card");
  assert.equal(await page.locator("#lc").textContent(),"3 jogos · 3 prontos para jogar");
  assert.ok(await page.locator("#grid .cv").evaluateAll(covers=>covers.every(c=>
   c.querySelector(".edition").getBoundingClientRect().bottom<c.querySelector("h3").getBoundingClientRect().top)));
  if(process.env.SHOTS){
   await page.waitForTimeout(650);
   await page.screenshot({path:"build/titulos-desktop.png"});
  }
  await page.evaluate(() => {
   window.mockPads=[];
   Object.defineProperty(navigator,"getGamepads",{value:()=>window.mockPads});
   window.pad=(index,button)=>({index,id:"Test"+index,connected:true,axes:[0,0],
     buttons:Array.from({length:16},(_,i)=>({pressed:i===button}))});
   mockPads=[pad(0),pad(1,9),pad(2)];
  });
  await page.waitForFunction(()=>S.con);
  await page.evaluate(()=>{mockPads[1]=pad(1)});
  await page.waitForSelector('#cdlgi [data-da="pwsel"]');
  await page.evaluate(()=>{mockPads[1]=pad(1,0)});
  await page.waitForFunction(()=>!CN.dlg);
  await page.evaluate(()=>{mockPads[1]=pad(1);cnTab(0)});
  await page.waitForTimeout(150);
  await page.evaluate(()=>{mockPads[1]=pad(1,15)});
  await page.waitForFunction(()=>S.ci===1);
  await page.evaluate(()=>{mockPads=[null,null,pad(2,15)]});
  await page.waitForFunction(()=>S.ci===2);
  await page.evaluate(()=>{mockPads=[]});
  await page.waitForFunction(()=>!padStates.size);
  assert.equal(await page.locator("#row .tile").count(),3);
  assert.deepEqual(await page.evaluate(()=> {
   const result=[
    [...readPads([pad(0,15),pad(2,15)],100)],
    [...readPads([pad(0,15),pad(2,15)],120)],
    [...readPads([pad(0,15),pad(2,15)],480)],
    [...readPads([pad(0,15),pad(2,0)],490)],
    [...readPads([pad(0,15),pad(2,0)],510)]
   ];
   readPads([],520);
   return result;
  }),[["right"],[],["right"],["a"],[]]);
  if(process.env.SHOTS){
   await page.waitForTimeout(2300);
   await page.screenshot({path:"build/titulos-console.png"});
  }
  await page.evaluate(()=>{CN.sec=0;cnTab(2)});
  await page.locator('#cmain [data-ca="ownsw"]').click();
  await page.evaluate(async()=>{await OWN.saving;cnTab(0)});
  assert.equal(await page.locator("#row .tile").count(),4);
  assert.deepEqual(errors,[]);
  console.log("Desktop e console OK. Títulos, filtro, controles 2/3, desconexão, repetição e ação simultânea.");
 } finally {
  await browser.close();
 }
})().catch(e=>{console.error(e);process.exitCode=1});
