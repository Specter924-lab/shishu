(function(){
"use strict";
const $=id=>document.getElementById(id);
const book=$("book"), paper=$("paper"), toc=$("contents"), prose=$("prose");
const storage="shishu.progress.1";
let key="", data=null, index=-1, ready=false, currentRequest=null, timer, openedFromHome=false;
function readSetting(k, fallback){
  try{return JSON.parse(localStorage.getItem(k))??fallback;}catch(e){return fallback;}
}
function writeSetting(k,v){
  try{localStorage.setItem(k,JSON.stringify(v));}catch(e){}
}
let marks=readSetting(storage,[]);
if(!Array.isArray(marks))marks=[];
let size=readSetting("shishu.font",20);
function style(dark){
  size=Math.min(32,Math.max(16,Number(size)||20));
  book.style.setProperty("--size",size+"px");
  book.classList.toggle("dark",dark);
  $("theme").textContent=dark?"日间":"夜间";
  $("moreSize").disabled=size>=32;
  $("less").disabled=size<=16;
}
style(readSetting("shishu.dark",false));
$("theme").onclick=()=>{
  const dark=!book.classList.contains("dark");
  style(dark);writeSetting("shishu.dark",dark);
};
function position(){
  return Math.max(0,Math.min(1,paper.scrollTop/Math.max(1,paper.scrollHeight-paper.clientHeight)));
}
function moveTo(ratio){
  paper.scrollTop=(paper.scrollHeight-paper.clientHeight)*ratio;
  updateBar();
}
function updateBar(){
  $("tracker").firstElementChild.style.width=(position()*100)+"%";
}
function resize(step){
  const ratio=position();
  size+=step;style(book.classList.contains("dark"));
  writeSetting("shishu.font",size);moveTo(ratio);
}
$("less").onclick=()=>resize(-2);
$("moreSize").onclick=()=>resize(2);
function resumeLink(){
  const prev=marks[0];
  $("resume").hidden=!prev;
  if(prev){
    $("resume").href="#read/"+prev.key;
    $("resume").textContent="继续阅读 · "+prev.title+"　"+prev.chapter;
  }
}
function save(){
  clearTimeout(timer);
  if(!ready||!book.open||paper.hidden||!$("keep").checked)return;
  const entry=data.entries[index];
  marks=marks.filter(x=>x.key!==key).slice(0,99);
  marks.unshift({key,title:data.title,id:entry.id,chapter:entry.name,ratio:position()});
  writeSetting(storage,marks);resumeLink();
}
window.addEventListener("clearReading",()=>{marks=[];writeSetting(storage,marks);resumeLink();});
window.addEventListener("pagehide",save);
document.addEventListener("visibilitychange",()=>{if(document.hidden)save();});
paper.onscroll=()=>{updateBar();clearTimeout(timer);timer=setTimeout(save,300);};
function request(){
  currentRequest?.abort();
  currentRequest=new AbortController();
  return currentRequest;
}
async function get(path,ctl,asText=false){
  const deadline=setTimeout(()=>ctl.abort(),30000);
  try{
    const res=await fetch(path,{signal:ctl.signal,cache:"no-store"});
    if(!res.ok){
      const problem=await res.json().catch(()=>({}));
      throw new Error(typeof problem.detail==="string"?problem.detail:"暂时无法读取，请稍后重试。");
    }
    return asText?await res.text():await res.json();
  }finally{clearTimeout(deadline);}
}
function publicText(text,id){
  const entries=[];
  const lines=text.replace(/\r/g,"").split("\n");
  const heading=lines.slice(0,15).find(s=>/Gutenberg eBook of/i.test(s))||"";
  let part,chars=0;
  const start=lines.findIndex(t=>/^\*{3}\s*START OF/i.test(t));
  for(const raw of lines.slice(start+1)){
    const line=raw.trim();
    if(/^\*{3}\s*END OF/i.test(line))break;
    if(!line)continue;
    const head=/^第[〇零一二三四五六七八九十百千兩两廿0-9０-９]+[章回卷篇]/.test(line)&&line.length<70;
    if(!part||chars>10000||(head&&chars>500)){
      const n=entries.length+1;
      part={id:String(n),name:head?line:"第 "+n+" 节",lines:[]};
      entries.push(part);chars=0;
    }
    part.lines.push(line);chars+=line.length;
  }
  return {title:heading.replace(/^.*Gutenberg eBook of\s*/i,"").split(/ by /i)[0].trim()||"中文公版书",
    source:"古腾堡计划",entries,url:"https://www.gutenberg.org/ebooks/"+id};
}
function original(url){
  $("original").hidden=!url;
  if(url)$("original").href=url;
}
function errorMsg(e){
  $("rMessage").textContent=e.name==="AbortError"?"连接超时，请重试。":e.message;
  $("retryRead").hidden=false;
}
function controls(){
  $("prevRead").disabled=index<=0;
  $("nextRead").disabled=!data||index<0||index>=data.entries.length-1;
  $("nextEnd").hidden=!ready||$("nextRead").disabled;
  $("showToc").disabled=!data;
}
function listChapters(){
  const q=$("findChapter").value.trim(), fragment=document.createDocumentFragment();
  data.entries.forEach((row,n)=>{
    if(q&&!row.name.includes(q)&&String(n+1)!==q)return;
    const btn=document.createElement("button");
    btn.dataset.n=String(n);
    btn.setAttribute("aria-current",n===index?"true":"false");
    if(row.locked)btn.className="locked";
    btn.textContent=(row.locked?"🔒 ":"")+row.name;
    fragment.appendChild(btn);
  });
  $("chapters").replaceChildren(fragment);
  if(!$("chapters").childElementCount)$("chapters").textContent="未找到章节";
}
function toggleList(show){
  if(show)save();
  paper.hidden=show;
  toc.hidden=!show;
  $("showToc").textContent=show?"正文":"目录";
  $("showToc").setAttribute("aria-expanded",String(show));
  if(show){
    $("counter").textContent=data.entries.length+" 条 · 🔒 原站锁定";
    $("findChapter").value="";
    listChapters();
    const active=toc.querySelector('[aria-current="true"]');
    toc.scrollTop=active?Math.max(0,active.offsetTop-160):0;
  }else updateBar();
}
$("findChapter").oninput=listChapters;
$("chapters").onclick=e=>{
  const btn=e.target.closest("[data-n]");
  if(!btn)return;
  const n=Number(btn.dataset.n);
  toggleList(false);
  if(n!==index)loadChapter(n);
};
$("showToc").onclick=()=>toggleList(toc.hidden);
$("refreshToc").onclick=()=>loadBook(key,true);
function showBody(doc,ratio){
  original(doc.url);
  const frag=document.createDocumentFragment();
  doc.paragraphs.forEach(line=>{
    const p=document.createElement("p");
    p.textContent=line;frag.appendChild(p);
  });
  prose.replaceChildren(frag);
  $("retryRead").hidden=true;
  $("checkOther").hidden=true;
  $("rMessage").textContent=doc.source?"本章来自"+doc.source+" · "+doc.name+"，下一章仍按原目录查找。":"";
  ready=true;controls();moveTo(ratio);save();
}
const alternativeLinks=document.createElement("div");
$("rMessage").after(alternativeLinks);
async function checkOther(ratio){
  alternativeLinks.replaceChildren();
  const ctl=request();
  const row=data.entries[index];
  const web=document.createElement("div");
  alternativeLinks.appendChild(web);
  window.searchWeb(web,data.title,data.author||"",row.name,ctl.signal);
  $("checkOther").hidden=true;
  $("retryRead").hidden=true;
  $("rMessage").textContent=(row.locked?"🔒 原站已锁定。":"原站未返回正文。")+"正在核对其他平台的作者、书名和章节…";
  try{
    const doc=await get("/api/alternate/"+key+"/"+row.id,ctl);
    if(ctl!==currentRequest)return;
    if(doc.paragraphs.length){web.remove();ctl.abort();showBody(doc,ratio);return;}
    $("rMessage").textContent=(row.locked?"🔒 原站已锁定。":"")+doc.message;
    if(doc.checks?.length){
      const panel=document.createElement("details");
      const summary=document.createElement("summary");
      summary.textContent="各平台核对结果";
      panel.appendChild(summary);
      for(const check of doc.checks){
        const item=document.createElement("div");
        item.style.cssText="font-size:14px;line-height:1.7;margin:8px 0;color:var(--dim)";
        item.textContent=check.source+" · "+check.status+
          (check.queries?"（检索 "+check.queries+" 次）":"")+
          (check.warning?" · "+check.warning:"");
        panel.appendChild(item);
      }
      alternativeLinks.appendChild(panel);
    }
    for(const link of doc.links||[]){
      if(!link.url.startsWith("https://"))continue;
      const a=document.createElement("a");
      a.textContent=link.source+" · 需到原站查看 ↗";
      a.href=link.url;
      a.target="_blank";
      a.rel="noopener noreferrer";
      a.style.display="block";
      alternativeLinks.appendChild(a);
    }
  }catch(e){
    if(ctl!==currentRequest)return;
    $("rMessage").textContent="未能完成跨站核对，请稍后重试。";
  }
  $("checkOther").hidden=false;
  $("retryRead").hidden=!!row.locked;
}
$("checkOther").onclick=()=>checkOther(0);
async function loadChapter(n,ratio=0){
  if(!data||!data.entries[n])return;
  save();
  ready=false;
  const ctl=request();
  $("checkOther").hidden=true;
  alternativeLinks.replaceChildren();
  index=n;
  const row=data.entries[n];
  $("byline").textContent=data.source+"　·　"+(n+1)+" / "+data.entries.length;
  $("chapterName").textContent=row.name;
  prose.replaceChildren();
  paper.scrollTop=0;
  $("retryRead").hidden=true;
  $("rMessage").textContent="正在加载正文…";
  original(data.url);controls();updateBar();
  try{
    const doc=row.lines?{paragraphs:row.lines,url:data.url}:await get("/api/reader/"+key+"/"+row.id,ctl);
    if(ctl!==currentRequest)return;
    original(doc.url);
    if(doc.locked||!doc.paragraphs.length){
      await checkOther(ratio);
      return;
    }
    showBody(doc,ratio);
  }catch(e){
    if(ctl!==currentRequest)return;
    if(!row.lines)await checkOther(ratio);
    else errorMsg(e);
  }
}
$("prevRead").onclick=()=>loadChapter(index-1);
$("nextEnd").onclick=$("nextRead").onclick=()=>loadChapter(index+1);
$("retryRead").onclick=()=>data?loadChapter(index):loadBook(key,true);
async function loadBook(id,refresh=false){
  alternativeLinks.replaceChildren();
  save();ready=false;key=id;index=-1;data=null;
  const ctl=request();
  if(!book.open)book.showModal();
  toggleList(false);
  $("bookTitle").textContent="拾书阅读";
  $("byline").textContent=$("chapterName").textContent="";
  $("rMessage").textContent="正在打开书籍…";
  $("retryRead").hidden=true;
  $("checkOther").hidden=true;
  $("chapters").replaceChildren();prose.replaceChildren();original(null);controls();
  try{
    const pg=key.startsWith("pg/");
    const info=pg?publicText(await get("/download/"+key.slice(3)+"/txt",ctl,true),key.slice(3))
      :await get("/api/reader/"+key+(refresh?"?refresh=true":""),ctl);
    if(ctl!==currentRequest)return;
    if(!info.entries.length)throw new Error("暂无可读章节");
    data=info;
    $("bookTitle").textContent=data.title;
    const mark=marks.find(x=>x.key===key);
    const n=mark?data.entries.findIndex(row=>row.id===mark.id):-1;
    loadChapter(n<0?0:n,n<0?0:mark.ratio);
  }catch(e){if(ctl===currentRequest)errorMsg(e);}
}
function route(){
  const m=location.hash.match(/^#read\/((?:pg|zh|sf|sd|ciweimao|qq|qidian|hongxiu|readnovel)\/\d{1,20})$/);
  if(m){loadBook(m[1]);return;}
  save();ready=false;
  currentRequest?.abort();currentRequest=null;data=null;
  prose.replaceChildren();$("chapters").replaceChildren();
  if(book.open)book.close();
  openedFromHome=false;
}
function exit(){
  if(!toc.hidden){toggleList(false);return;}
  if(openedFromHome)history.back();
  else{history.replaceState(null,"",location.pathname+location.search);route();}
}
$("exitBook").onclick=exit;
book.oncancel=e=>{e.preventDefault();exit();};
document.addEventListener("click",e=>{
  if(e.target.closest('a[href^="#read/"]'))openedFromHome=true;
});
window.addEventListener("hashchange",route);
resumeLink();route();
})();
