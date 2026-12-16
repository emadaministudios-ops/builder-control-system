
(() => {
"use strict";
const $ = id => document.getElementById(id);
const state={base:location.origin,token:"",connected:false,view:"build",refreshing:false,pollTimer:null,currentJobId:null,refreshBuildStatus:null};
const esc=v=>String(v??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const short=(v,n=160)=>{const s=String(v??"");return s.length>n?s.slice(0,n)+"…":s;};
const date=v=>v?new Date(v).toLocaleString():"—";
const infoTip=(message,label="More information")=>'<span class="info-tip" tabindex="0" role="note" aria-label="'+esc(label)+'" title="'+esc(message)+'">i</span>';
const statusClass=s=>["completed","passed","approved","promoted"].includes(String(s).toLowerCase())?"good":["failed","blocked","rejected","error"].includes(String(s).toLowerCase())?"bad":"warn";
function notice(msg,bad=false){const el=$("notice");el.innerHTML=bad?'BCS needs attention '+infoTip(msg,"Diagnostic details"):esc(msg);el.classList.remove("hidden");el.style.borderColor=bad?"#78434a":"#6a5431";}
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
 if(state.connected)refresh({quiet:true}).catch(e=>notice(e.message,true));
}
async function refresh({quiet=false}={}){
 if(!state.connected){notice("Connect to the BCS API before refreshing.",true);return;}
 if(state.refreshing)return;
 if(state.view==="build"){
  clearNotice();
  const data=await api("/v1/execution-jobs");
  const jobs=(data.jobs||[]).filter(item=>item.job_type==="build_request");
  const select=$("build-history");
  const preferred=state.currentJobId||select.value||jobs[0]?.job_id||"";
  select.innerHTML='<option value="">Select a previous build…</option>'+jobs.map(item=>{
   const objective=item.metadata?.objective||item.job_id;
   return '<option value="'+esc(item.job_id)+'">'+esc(short(objective,72))+' · '+esc(item.state||"unknown")+' · '+esc(date(item.updated_at||item.created_at))+'</option>';
  }).join("");
  if(preferred&&jobs.some(item=>item.job_id===preferred))select.value=preferred;
  if(state.currentJobId&&typeof state.refreshBuildStatus==="function"){
   await state.refreshBuildStatus();
   if(!quiet)notice("Selected build status refreshed.");
  }else if(select.value){
   await pollBuild(select.value);
   if(!quiet)notice("Build history refreshed.");
  }else if(!quiet){
   notice("No saved build jobs have been recorded yet.");
  }
  $("connection-label").textContent="API connected";
  return;
 }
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
  if(errors.length)notice(errors.map(x=>x.reason.message).join(" · "),true);
  else if(!quiet)notice("Workspace refreshed.");
  const val=i=>results[i]?.status==="fulfilled"?results[i].value:{};
  if(state.view==="work"){
   const tasks=val(0).tasks||[],jobs=val(1).jobs||[];
   const active=["queued","running","blocked","pending","awaiting_input"];
   const at=tasks.filter(x=>active.includes(String(x.state||"").toLowerCase()));
   const aj=jobs.filter(x=>active.includes(String(x.state||"").toLowerCase()));
   const finished=jobs.filter(x=>!active.includes(String(x.state||"").toLowerCase()));
   $("tasks-body").innerHTML=at.length?at.map(x=>'<tr><td><strong>'+esc(short(x.task?.objective||x.objective,100))+'</strong><div class="item-meta">'+esc(x.task?.task_id||x.task_id||"")+'</div></td><td>'+esc(x.assigned_worker_id||"Unassigned")+'</td><td><span class="status '+statusClass(x.state)+'">'+esc(x.state)+'</span></td><td>'+esc(date(x.updated_at))+'</td></tr>').join(""):'<tr><td colspan="4" class="empty">No active specialist tasks.</td></tr>';
   $("jobs-list").innerHTML=aj.length?aj.map(x=>'<article class="item"><div class="item-main"><div class="item-title">'+esc(x.job_type||"Build")+' · '+esc(x.job_id)+'</div><div class="item-meta">Updated: '+esc(date(x.updated_at||x.created_at))+(x.error?'<br>Issue '+infoTip(x.error,"Execution issue details"):"")+'</div></div><span class="status '+statusClass(x.state)+'">'+esc(x.state)+'</span></article>').join(""):'<p class="empty">No active execution jobs.</p>';
   $("results-list").innerHTML=finished.length?finished.map(x=>{
    const outcomes=Array.isArray(x.outcomes)?x.outcomes:[];
    const detail=outcomes.length?outcomes.map(o=>{
     const result=o.result||{},qa=o.qa||{},files=Array.isArray(result.changed_files)?result.changed_files:[];
     return '<article class="item result-item"><div class="item-main"><div class="item-title">'+esc(o.worker_id||o.task_id||"Agent")+' · '+esc(o.state||"unknown")+'</div><div class="item-meta">'+esc(o.task_id||"")+(o.reason?'<br>Details '+infoTip(o.reason,"Task handoff details"):"")+(result.summary?'<br><strong>Summary:</strong> '+esc(result.summary):"")+(files.length?'<br><strong>Changed files:</strong> '+esc(files.join(", ")):"")+(qa.status?'<br><strong>QA:</strong> '+esc(qa.status)+(qa.reason?" "+infoTip(qa.reason,"QA status details"):""):"")+'</div></div></article>';
    }).join(""):'<p class="empty">No agent outcome details were recorded for this job.</p>';
    return '<article class="item result-job"><div class="item-main"><div class="item-title">'+esc(x.job_type||"Build")+' · '+esc(x.job_id)+'</div><div class="item-meta">Updated: '+esc(date(x.updated_at||x.created_at))+(x.error?'<br>Execution details '+infoTip(x.error,"Execution issue details"):"")+'</div></div><span class="status '+statusClass(x.state)+'">'+esc(x.state)+'</span><details class="result-details"><summary>View '+outcomes.length+' task result(s) and evidence</summary><div class="stack">'+detail+'</div></details></article>';
   }).join(""):'<p class="empty">No completed or terminal job results yet. Results will be retained here after execution finishes.</p>';
   $("last-updated").textContent="Updated "+new Date().toLocaleTimeString();
  }else if(state.view==="reviews"){
   const a=val(0).approvals||[];
   $("approvals-list").innerHTML=a.length?a.map(x=>'<article class="item"><div class="item-main"><div class="item-title">'+esc(x.capability)+' · '+esc(x.request_id)+'</div><div class="item-meta">Task: '+esc(x.task_id)+' · Worker: '+esc(x.worker_id)+'<br>Created: '+esc(date(x.created_at))+(x.reason?'<br>'+esc(x.reason):"")+(String(x.status||"").toLowerCase()==="expired"?'<br><strong>Approval expired:</strong> this permission cannot be reused. BCS must create a fresh approval request before repeating the protected action.':"")+'</div></div><div class="item-actions"><span class="status '+statusClass(x.status)+'">'+esc(x.status)+'</span>'+(x.status==="pending"?'<button class="button primary" data-approval="'+esc(x.request_id)+'" data-decision="true">Approve</button><button class="button" data-approval="'+esc(x.request_id)+'" data-decision="false">Reject</button>':"")+'</div></article>').join(""):'<p class="empty">No approval requests.</p>';
  }else if(state.view==="integrations"){
   const i=val(0).integrations||[],p=val(1).promotion_requests||[];
   $("integrations-list").innerHTML=i.length?i.map(x=>'<article class="item"><div class="item-main"><div class="item-title">'+esc(x.integration_id)+' · '+esc(x.branch||"integration branch")+'</div><div class="item-meta">Commit: '+esc(x.commit_sha||"—")+'<br>Workspace groups: '+esc((x.included_groups||[]).join(", "))+'<br>'+esc(x.reason||"")+'</div></div><div class="item-actions"><span class="status '+statusClass(x.status)+'">'+esc(x.status)+'</span>'+(x.download_url?'<button class="button primary" data-download-integration="'+esc(x.integration_id)+'">Download ZIP</button>':"")+(x.status==="awaiting_qa"?'<button class="button" data-qa="'+esc(x.integration_id)+'">Run QA</button><button class="button" data-promote="'+esc(x.integration_id)+'">Request promotion</button>':"")+'</div></article>').join(""):'<p class="empty">No integration branches.</p>';
   $("promotions-list").innerHTML=p.length?p.map(x=>'<article class="item"><div class="item-main"><div class="item-title">'+esc(x.request_id)+' · '+esc(x.integration_id)+'</div><div class="item-meta">Commit: '+esc(x.commit_sha)+' · Target: '+esc(x.target_branch)+'<br>QA run: '+esc(x.qa_run_id)+' · Approver: '+esc(x.promoted_by||"Pending")+'</div></div><div class="item-actions"><span class="status '+statusClass(x.status)+'">'+esc(x.status)+'</span>'+(x.status==="pending"?'<button class="button primary" data-execute-promotion="'+esc(x.request_id)+'">Execute approved promotion</button>':"")+'</div></article>').join(""):'<p class="empty">No promotion requests.</p>';
  }else if(state.view==="projects"){
   const projects=(val(0).projects||[]).sort((a,b)=>new Date(b.updated_at||0)-new Date(a.updated_at||0));
   $("projects-list").innerHTML=projects.length?projects.map(x=>'<article class="item project-card"><div class="item-main"><div class="item-title">'+esc(x.project_id)+'</div><div class="item-meta">Branch: '+esc(x.branch)+' · Base: '+esc(x.base_ref)+'<br>Status: '+esc(x.status)+' · Changed files: '+esc((x.changed_files||[]).length)+'</div></div><div class="item-actions"><span class="status '+statusClass(x.status)+'">'+esc(x.status)+'</span><button class="button" data-download-project="'+esc(x.project_id)+'">Download full ZIP</button></div><div class="project-files"><strong>Generated files</strong>'+((x.changed_files||[]).length?x.changed_files.map(f=>'<div class="project-file"><code>'+esc(f)+'</code><div class="file-actions"><button class="button" data-open-file="'+esc(x.project_id)+'" data-file-path="'+esc(f)+'">Open</button><button class="button" data-download-file="'+esc(x.project_id)+'" data-file-path="'+esc(f)+'">Download</button></div></div>').join(""):'<p class="empty">No changed files recorded yet.</p>')+'</div></article>').join(''):'<p class="empty">No saved projects yet. Generated project records will appear here.</p>';
  }
 }finally{state.refreshing=false;}
}
async function pollBuild(jobId){
 if(state.pollTimer)clearInterval(state.pollTimer);
 state.currentJobId=jobId;
 const update=async()=>{
  try{
   const data=await api("/v1/execution-jobs/"+encodeURIComponent(jobId));
   const job=data.job||{},s=String(job.state||"queued"),outcomes=job.outcomes||[];
   const qaPending=outcomes.some(o=>["queued_remote","pending","running"].includes(String(o.qa?.status||"").toLowerCase()));
   const taskFailure=outcomes.some(o=>["failed","blocked","error"].includes(String(o.state||"").toLowerCase())||String(o.qa?.status||"").toLowerCase()==="blocked");
   const lines=outcomes.map(o=>'<li>'+esc(o.worker_id||o.task_id||"Agent")+': '+esc(o.state||"pending")+(o.result?.summary?" — "+esc(short(o.result.summary,240)):"")+(o.reason?" "+infoTip(o.reason,"Task handoff details"):"")+(o.qa?.status?" · QA: "+esc(o.qa.status):"")+(o.qa?.reason?" "+infoTip(o.qa.reason,"QA status details"):"")+'</li>').join("");
   const done=["completed","partial","failed","cancelled","blocked"].includes(s.toLowerCase());
   const deliverableReady=s.toLowerCase()==="completed"&&!taskFailure&&!qaPending;
   const headline=qaPending&&!taskFailure?"Work completed — final QA verification is still pending":deliverableReady?"Task completed":"Task incomplete — no final deliverable is available";
   $("build-result").innerHTML='<strong>'+esc(headline)+'</strong><div class="item-meta">Job: '+esc(job.job_id||jobId)+' · Updated: '+esc(date(job.updated_at||job.created_at))+'</div>'+(job.error?'<p class="item-meta">Execution details '+infoTip(job.error,"Execution issue details")+'</p>':"")+(lines?'<ul>'+lines+'</ul>':'<p>BCS is planning and executing this build. This response updates automatically.</p>');
   if(done){clearInterval(state.pollTimer);state.pollTimer=null;state.currentJobId=null;state.refreshBuildStatus=null;notice(headline,!deliverableReady);$("latest-deliverable").classList.remove("hidden");if(deliverableReady){$("latest-deliverable").innerHTML='<div style="padding:14px"><strong>Completed deliverable</strong><p class="item-meta">'+esc(outcomes.length)+' verified task outcome(s). Individual files are available in Projects.</p><button class="button primary" id="open-latest-projects" type="button">View generated files</button></div>';$("open-latest-projects").addEventListener("click",()=>setView("projects"));}else{$("latest-deliverable").innerHTML='<div style="padding:14px"><strong>Work not ready for delivery</strong><p class="item-meta">BCS has not produced a verified final deliverable for this request. Diagnostic details are available from the information indicators.</p></div>';}}
  }catch(err){$("build-result").textContent="Build was accepted, but status retrieval failed: "+err.message;clearInterval(state.pollTimer);state.pollTimer=null;}
 };
 state.refreshBuildStatus=update;
 $("build-result").classList.remove("hidden");
 state.pollTimer=setInterval(update,4000);
 await update();
}
$("connect-form").addEventListener("submit",async e=>{
 e.preventDefault();state.base=$("api-url").value.trim()||location.origin;state.token=$("api-token").value.trim();
 try{await api("/health");state.connected=true;$("connection-panel").classList.add("hidden");$("connection-label").textContent="API connected";notice("Connected to BCS.");await refresh();}
 catch(err){state.connected=false;notice(err.message,true);}
});
$("refresh").addEventListener("click",async()=>{
 const button=$("refresh");if(button.disabled)return;button.disabled=true;button.setAttribute("aria-busy","true");
 try{await refresh();}catch(e){notice(e.message,true);}finally{button.disabled=false;button.removeAttribute("aria-busy");}
});
$("refresh-projects").addEventListener("click",async()=>{
 const button=$("refresh-projects");if(button.disabled)return;button.disabled=true;
 try{await refresh();}catch(e){notice(e.message,true);}finally{button.disabled=false;}
});
function toggleNavigation(){const shell=$("app-shell");if(window.matchMedia("(max-width: 900px)").matches)shell.classList.toggle("sidebar-open");else shell.classList.toggle("sidebar-collapsed");}
$("sidebar-toggle").addEventListener("click",toggleNavigation);
$("sidebar-backdrop").addEventListener("click",()=>$("app-shell").classList.remove("sidebar-open"));
document.querySelectorAll("[data-view]").forEach(link=>link.addEventListener("click",()=>{if(window.matchMedia("(max-width: 900px)").matches)$("app-shell").classList.remove("sidebar-open");}));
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
 result.textContent="Builder Control System is preparing a response...";
 try{
  const data=await api("/v1/chat",{method:"POST",body:JSON.stringify({message})});
  if(!data.reply)throw new Error("Builder Control System returned an empty response.");
  result.innerHTML='<div class="response-heading"><strong>Builder Control System response</strong></div><div class="response-body"></div><div class="item-meta">Answered '+esc(date(data.answered_at))+'</div>';
  result.querySelector(".response-body").textContent=data.reply;
  $("chat-message").value="";
 }catch(err){
  result.innerHTML='BCS could not complete this response. '+infoTip(err.message,"Response diagnostics");
  notice(err.message,true);
 }finally{
  btn.disabled=false;btn.textContent="↑";
 }
});
$("chat-message").addEventListener("keydown",e=>{if((e.ctrlKey||e.metaKey)&&e.key==="Enter")$("chat-form").requestSubmit();});
$("build-form").addEventListener("submit",async e=>{
 e.preventDefault();if(!state.connected)return notice("Connect to the BCS API first.",true);
 const btn=$("build-submit");btn.disabled=true;btn.textContent="…";$("build-result").classList.remove("hidden");$("build-result").textContent="Submitting build request to BCS…";
 try{
  const data=await api("/v1/builds",{method:"POST",body:JSON.stringify({objective:$("objective").value.trim(),acceptance_criteria:[]})});
  const jobId=data.job?.job_id;if(!jobId)throw new Error("No execution job ID was returned by BCS.");
  $("objective").value="";await pollBuild(jobId);
 }catch(err){$("build-result").innerHTML='BCS could not start or complete the task. '+infoTip(err.message,"Build diagnostics");notice(err.message,true);}
 finally{btn.disabled=false;btn.textContent="↗";}
});
$("objective").addEventListener("keydown",e=>{if((e.ctrlKey||e.metaKey)&&e.key==="Enter")$("build-form").requestSubmit();});
$("build-history").addEventListener("change",()=>{
 const jobId=$("build-history").value;
 if(jobId)pollBuild(jobId).catch(err=>notice(err.message,true));
});
document.addEventListener("click",async e=>{
 const b=e.target.closest("button");if(!b)return;
 try{
  if(b.dataset.openFile||b.dataset.downloadFile){const projectId=b.dataset.openFile||b.dataset.downloadFile,path=b.dataset.filePath;const openTab=b.dataset.openFile?window.open("about:blank","_blank"):null;const url=state.base.replace(/\/$/,"")+"/v1/projects/"+encodeURIComponent(projectId)+"/files/"+path.split("/").map(encodeURIComponent).join("/");const response=await fetch(url,{headers:{"Authorization":"Bearer "+state.token}});if(!response.ok){if(openTab)openTab.close();throw new Error("File could not be opened ("+response.status+").");}const blob=await response.blob(),objectUrl=URL.createObjectURL(blob);if(openTab)openTab.location.href=objectUrl;else{const a=document.createElement("a");a.href=objectUrl;a.download=path.split("/").pop();document.body.appendChild(a);a.click();a.remove();}setTimeout(()=>URL.revokeObjectURL(objectUrl),60000);}
  if(b.dataset.approval){const reason=prompt("Optional reason for this decision:")||"";await api("/v1/approvals/"+encodeURIComponent(b.dataset.approval)+"/decision",{method:"POST",body:JSON.stringify({approved:b.dataset.decision==="true",reason})});notice("Approval decision recorded.");await refresh();}
  if(b.dataset.qa){b.disabled=true;try{const result=await api("/v1/integrations/"+encodeURIComponent(b.dataset.qa)+"/qa",{method:"POST",body:JSON.stringify({})});notice("QA queued. BCS selected the trusted profile automatically: "+result.job.job_id);await refresh();}finally{b.disabled=false;}}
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
setInterval(()=>{if(state.connected&&!state.refreshing&&["work","reviews","integrations","projects"].includes(state.view))refresh({quiet:true}).catch(()=>{});},15000);
})();
