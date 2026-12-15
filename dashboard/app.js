
(() => {
"use strict";
const $ = id => document.getElementById(id);
const state={base:location.origin,token:"",connected:false,view:"build",refreshing:false,pollTimer:null};
const esc=v=>String(v??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const short=(v,n=160)=>{const s=String(v??"");return s.length>n?s.slice(0,n)+"Ã¢â‚¬Â¦":s;};
const date=v=>v?new Date(v).toLocaleString():"Ã¢â‚¬â€";
const statusClass=s=>["completed","passed","approved","promoted"].includes(String(s).toLowerCase())?"good":["failed","blocked","rejected","error"].includes(String(s).toLowerCase())?"bad":"warn";
function notice(msg,bad=false){const el=$("notice");el.textContent=msg;el.classList.remove("hidden");el.style.borderColor=bad?"#78434a":"#6a5431";}
function clearNotice(){$("notice").classList.add("hidden");}
async function api(path,options={}){
 const response=await fetch(state.base.replace(/\/$/,"")+path,{...options,headers:{"Authorization":"Bearer "+state.token,...(options.body?{"Content-Type":"application/json"}:{}),...(options.headers||{})}});
 const data=await response.json().catch(()=>({}));
 if(!response.ok)throw new Error(data.detail||("API request failed ("+response.status+")"));
 return data;
}
function setView(name){
 state.view=name;
 document.querySelectorAll(".view-panel").forEach(el=>el.classList.toggle("hidden",el.id!==name));
 document.querySelectorAll("[data-view]").forEach(el=>el.classList.toggle("active",el.dataset.view===name));
 if(state.connected)refresh().catch(e=>notice(e.message,true));
}
async function refresh(){
 if(!state.connected||state.refreshing)return;
 state.refreshing=true;
 try{
  clearNotice();
  const calls={
   work:[api("/v1/tasks"),api("/v1/execution-jobs")],
   reviews:[api("/v1/approvals")],
   integrations:[api("/v1/integrations"),api("/v1/integration-promotions")],
   projects:[api("/v1/projects")]
  }[state.view];
  if(!calls)return;
  const results=await Promise.allSettled(calls);
  const errors=results.filter(x=>x.status==="rejected");
  if(errors.length)notice(errors.map(x=>x.reason.message).join(" Ã‚Â· "),true);
  const val=i=>results[i]?.status==="fulfilled"?results[i].value:{};
  if(state.view==="work"){
   const tasks=val(0).tasks||[],jobs=val(1).jobs||[];
   const active=["queued","running","blocked","pending","awaiting_input"];
   const at=tasks.filter(x=>active.includes(String(x.state||"").toLowerCase()));
   const aj=jobs.filter(x=>active.includes(String(x.state||"").toLowerCase()));
   $("tasks-body").innerHTML=at.length?at.map(x=>'<tr><td><strong>'+esc(short(x.task?.objective||x.objective,100))+'</strong><div class="item-meta">'+esc(x.task?.task_id||x.task_id||"")+'</div></td><td>'+esc(x.assigned_worker_id||"Unassigned")+'</td><td><span class="status '+statusClass(x.state)+'">'+esc(x.state)+'</span></td><td>'+esc(date(x.updated_at))+'</td></tr>').join(""):'<tr><td colspan="4" class="empty">No active specialist tasks.</td></tr>';
   $("jobs-list").innerHTML=aj.length?aj.map(x=>'<article class="item"><div class="item-main"><div class="item-title">'+esc(x.job_type||"Build")+' Ã‚Â· '+esc(x.job_id)+'</div><div class="item-meta">Updated: '+esc(date(x.updated_at||x.created_at))+(x.error?'<br>Issue: '+esc(x.error):"")+'</div></div><span class="status '+statusClass(x.state)+'">'+esc(x.state)+'</span></article>').join(""):'<p class="empty">No active work. Older activity is kept in storage but not loaded into this test view.</p>';
   $("last-updated").textContent="Updated "+new Date().toLocaleTimeString();
  }else if(state.view==="reviews"){
   const a=val(0).approvals||[];
   $("approvals-list").innerHTML=a.length?a.map(x=>'<article class="item"><div class="item-main"><div class="item-title">'+esc(x.capability)+' Ã‚Â· '+esc(x.request_id)+'</div><div class="item-meta">Task: '+esc(x.task_id)+' Ã‚Â· Worker: '+esc(x.worker_id)+'<br>Created: '+esc(date(x.created_at))+(x.reason?'<br>'+esc(x.reason):"")+'</div></div><div class="item-actions"><span class="status '+statusClass(x.status)+'">'+esc(x.status)+'</span>'+(x.status==="pending"?'<button class="button primary" data-approval="'+esc(x.request_id)+'" data-decision="true">Approve</button><button class="button" data-approval="'+esc(x.request_id)+'" data-decision="false">Reject</button>':"")+'</div></article>').join(""):'<p class="empty">No approval requests.</p>';
  }else if(state.view==="integrations"){
   const i=val(0).integrations||[],p=val(1).promotion_requests||[];
   $("integrations-list").innerHTML=i.length?i.map(x=>'<article class="item"><div class="item-main"><div class="item-title">'+esc(x.integration_id)+' Ã‚Â· '+esc(x.branch||"integration branch")+'</div><div class="item-meta">Commit: '+esc(x.commit_sha||"Ã¢â‚¬â€")+'<br>Workspace groups: '+esc((x.included_groups||[]).join(", "))+'<br>'+esc(x.reason||"")+'</div></div><div class="item-actions"><span class="status '+statusClass(x.status)+'">'+esc(x.status)+'</span>'+(x.download_url?'<button class="button primary" data-download-integration="'+esc(x.integration_id)+'">Download ZIP</button>':"")+(x.status==="awaiting_qa"?'<button class="button" data-qa="'+esc(x.integration_id)+'">Run QA</button><button class="button" data-promote="'+esc(x.integration_id)+'">Request promotion</button>':"")+'</div></article>').join(""):'<p class="empty">No integration branches.</p>';
   $("promotions-list").innerHTML=p.length?p.map(x=>'<article class="item"><div class="item-main"><div class="item-title">'+esc(x.request_id)+' Ã‚Â· '+esc(x.integration_id)+'</div><div class="item-meta">Commit: '+esc(x.commit_sha)+' Ã‚Â· Target: '+esc(x.target_branch)+'<br>QA run: '+esc(x.qa_run_id)+' Ã‚Â· Approver: '+esc(x.promoted_by||"Pending")+'</div></div><div class="item-actions"><span class="status '+statusClass(x.status)+'">'+esc(x.status)+'</span>'+(x.status==="pending"?'<button class="button primary" data-execute-promotion="'+esc(x.request_id)+'">Execute approved promotion</button>':"")+'</div></article>').join(""):'<p class="empty">No promotion requests.</p>';
  }else if(state.view==="projects"){
   const projects=val(0).projects||[];
   $("projects-list").innerHTML=projects.length?projects.map(x=>'<article class="item"><div class="item-main"><div class="item-title">'+esc(x.project_id)+'</div><div class="item-meta">Branch: '+esc(x.branch)+' Ã‚Â· Base: '+esc(x.base_ref)+'<br>Status: '+esc(x.status)+' Ã‚Â· Changed files: '+esc((x.changed_files||[]).length)+'</div></div><div class="item-actions"><span class="status '+statusClass(x.status)+'">'+esc(x.status)+'</span><button class="button primary" data-download-project="'+esc(x.project_id)+'">Download ZIP</button></div></article>').join(""):'<p class="empty">No saved projects yet. Generated project records will appear here.</p>';
  }
 }finally{state.refreshing=false;}
}
async function pollBuild(jobId){
 if(state.pollTimer)clearInterval(state.pollTimer);
 const update=async()=>{
  try{
   const data=await api("/v1/execution-jobs/"+encodeURIComponent(jobId));
   const job=data.job||{},s=String(job.state||"queued"),outcomes=job.outcomes||[];
   const lines=outcomes.map(o=>'<li>'+esc(o.worker_id||o.task_id||"Agent")+': '+esc(o.state||"pending")+(o.result?.summary?" Ã¢â‚¬â€ "+esc(short(o.result.summary,240)):"")+(o.reason?" Ã¢â‚¬â€ "+esc(short(o.reason,180)):"")+'</li>').join("");
   const done=["completed","failed","cancelled","blocked"].includes(s.toLowerCase());
   $("build-result").innerHTML='<strong>Build '+esc(s)+'</strong><div class="item-meta">Job: '+esc(job.job_id||jobId)+' Ã‚Â· Updated: '+esc(date(job.updated_at||job.created_at))+'</div>'+(job.error?'<p>'+esc(job.error)+'</p>':"")+(lines?'<ul>'+lines+'</ul>':'<p>BCS is planning and executing this build. This response updates automatically.</p>');
   if(done){clearInterval(state.pollTimer);state.pollTimer=null;notice("Build "+s+". Open Activity for active agent work or Projects for saved deliverables.");}
  }catch(err){$("build-result").textContent="Build was accepted, but status retrieval failed: "+err.message;clearInterval(state.pollTimer);state.pollTimer=null;}
 };
 $("build-result").classList.remove("hidden");
 state.pollTimer=setInterval(update,4000);
 await update();
}
$("connect-form").addEventListener("submit",async e=>{
 e.preventDefault();state.base=$("api-url").value.trim()||location.origin;state.token=$("api-token").value.trim();
 try{await api("/health");state.connected=true;$("connection-panel").classList.add("hidden");$("connection-label").textContent="API connected";notice("Connected to BCS.");await refresh();}
 catch(err){state.connected=false;notice(err.message,true);}
});
$("refresh").addEventListener("click",()=>refresh().catch(e=>notice(e.message,true)));
$("refresh-projects").addEventListener("click",()=>{if(state.view==="projects")refresh().catch(e=>notice(e.message,true));});
$("sidebar-toggle").addEventListener("click",()=>{$("app-shell").classList.toggle("sidebar-collapsed");});
$("connection-shortcut").addEventListener("click",()=>{$("connection-panel").classList.remove("hidden");$("connection-panel").scrollIntoView({behavior:"smooth",block:"center"});});
document.querySelectorAll("[data-view]").forEach(link=>link.addEventListener("click",e=>{e.preventDefault();setView(link.dataset.view);}));
$("chat-form").addEventListener("submit",async e=>{
 e.preventDefault();
 if(!state.connected)return notice("Connect to the BCS API first.",true);
 const message=$("chat-message").value.trim();
 if(!message)return;
 const btn=$("chat-submit"),result=$("chat-result");
 btn.disabled=true;btn.textContent="...";
 result.classList.remove("hidden");
 result.textContent="BCS is preparing a response...";
 try{
  const data=await api("/v1/chat",{method:"POST",body:JSON.stringify({message})});
  if(!data.reply)throw new Error("BCS returned an empty response.");
  result.innerHTML='<div class="response-heading"><strong>BCS response</strong><span class="item-meta">'+esc(data.provider||"provider")+' · '+esc(data.model||"model")+'</span></div><div class="response-body"></div><div class="item-meta">Answered '+esc(date(data.answered_at))+'</div>';
  result.querySelector(".response-body").textContent=data.reply;
  $("chat-message").value="";
 }catch(err){
  result.textContent="BCS could not answer: "+err.message;
  notice(err.message,true);
 }finally{
  btn.disabled=false;btn.textContent="↑";
 }
});
$("chat-message").addEventListener("keydown",e=>{if((e.ctrlKey||e.metaKey)&&e.key==="Enter")$("chat-form").requestSubmit();});
$("build-form").addEventListener("submit",async e=>{
 e.preventDefault();if(!state.connected)return notice("Connect to the BCS API first.",true);
 const btn=$("build-submit");btn.disabled=true;btn.textContent="Ã¢â‚¬Â¦";$("build-result").classList.remove("hidden");$("build-result").textContent="Submitting build request to BCSÃ¢â‚¬Â¦";
 try{
  const data=await api("/v1/builds",{method:"POST",body:JSON.stringify({objective:$("objective").value.trim(),acceptance_criteria:[]})});
  const jobId=data.job?.job_id;if(!jobId)throw new Error("No execution job ID was returned by BCS.");
  $("objective").value="";await pollBuild(jobId);
 }catch(err){$("build-result").textContent="Build could not start: "+err.message;notice(err.message,true);}
 finally{btn.disabled=false;btn.textContent="Ã¢â€ â€˜";}
});
$("objective").addEventListener("keydown",e=>{if((e.ctrlKey||e.metaKey)&&e.key==="Enter")$("build-form").requestSubmit();});
document.addEventListener("click",async e=>{
 const b=e.target.closest("button");if(!b)return;
 try{
  if(b.dataset.approval){const reason=prompt("Optional reason for this decision:")||"";await api("/v1/approvals/"+encodeURIComponent(b.dataset.approval)+"/decision",{method:"POST",body:JSON.stringify({approved:b.dataset.decision==="true",reason})});notice("Approval decision recorded.");await refresh();}
  if(b.dataset.qa){const profile=prompt("Enter the server-configured QA profile ID:");if(!profile)return;const result=await api("/v1/integrations/"+encodeURIComponent(b.dataset.qa)+"/qa",{method:"POST",body:JSON.stringify({profile_id:profile})});notice("QA queued: "+result.job.job_id);await refresh();}
  if(b.dataset.promote){const result=await api("/v1/integrations/"+encodeURIComponent(b.dataset.promote)+"/promotion-requests",{method:"POST"});notice("Promotion approval request created: "+result.approval.request_id);await refresh();}
  if(b.dataset.executePromotion){if(!confirm("Execute this already-approved fast-forward to development? main will not be changed."))return;await api("/v1/integration-promotions/"+encodeURIComponent(b.dataset.executePromotion)+"/execute",{method:"POST"});notice("Development promotion completed.");await refresh();}
  const downloadId=b.dataset.downloadIntegration||b.dataset.downloadProject;
  if(downloadId){
   const isProject=!!b.dataset.downloadProject;
   const endpoint=isProject?"/v1/projects/":"/v1/integrations/";
   const response=await fetch(state.base.replace(/\/$/,"")+endpoint+encodeURIComponent(downloadId)+"/download",{headers:{"Authorization":"Bearer "+state.token}});
   if(!response.ok){const data=await response.json().catch(()=>({}));throw new Error(data.detail||("Download failed ("+response.status+")"));}
   const blob=await response.blob(),url=URL.createObjectURL(blob),a=document.createElement("a");a.href=url;a.download=downloadId.replace(/[^a-zA-Z0-9_-]+/g,"-")+".zip";document.body.appendChild(a);a.click();a.remove();URL.revokeObjectURL(url);notice("Project download started.");
  }
 }catch(err){notice(err.message,true);}
});
$("api-url").value=location.origin;
setView("build");
setInterval(()=>{if(state.connected&&!state.refreshing&&["work","reviews","integrations","projects"].includes(state.view))refresh().catch(()=>{});},15000);
})();
