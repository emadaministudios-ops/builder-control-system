(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const state = { base: location.origin, token: "", connected: false, integrations: [], history: {tasks:[],jobs:[]}, refreshing:false };
  const esc = (value) => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  const short = (value, n=110) => { const s=String(value ?? ""); return s.length>n ? s.slice(0,n)+"…" : s; };
  const date = (value) => value ? new Date(value).toLocaleString() : "—";
  const statusClass = (s) => ["completed","passed","approved","promoted"].includes(String(s).toLowerCase()) ? "good" : ["failed","blocked","rejected","error"].includes(String(s).toLowerCase()) ? "bad" : "warn";
  function notice(message, bad=false) { const el=$("notice"); el.textContent=message; el.classList.remove("hidden"); el.style.borderColor=bad?"#78434a":"#6a5431"; el.style.background=bad?"#321f26":"#302817"; }
  function clearNotice(){ $("notice").classList.add("hidden"); }
  async function api(path, options={}) {
    const response = await fetch(state.base.replace(/\/$/,"")+path, { ...options, headers: { "Authorization":"Bearer "+state.token, ...(options.body?{"Content-Type":"application/json"}:{}), ...(options.headers||{}) } });
    const data = await response.json().catch(()=>({}));
    if (!response.ok) throw new Error(data.detail || ("API request failed ("+response.status+")"));
    return data;
  }
  function setStat(id,n){ $(id).textContent=n; }
  async function refresh() {
    if(!state.connected) return notice("Connect with your BCS API address and bearer token to load live workspace data.");
    if(state.refreshing) return;
    state.refreshing=true;
    try {
      clearNotice();
      const results = await Promise.allSettled([
        api("/v1/tasks"),api("/v1/execution-jobs"),api("/v1/approvals"),
        api("/v1/integrations"),api("/v1/integration-promotions"),api("/v1/projects")
      ]);
      const [tasks,jobs,approvals,integrations,promotions,projects]=results;
      const failed=results.filter(r=>r.status==="rejected");
      if(failed.length) notice(failed.map(r=>r.reason.message).join(" ? "),true);
      const t=tasks.status==="fulfilled"?tasks.value.tasks||[]:[];
      const j=jobs.status==="fulfilled"?jobs.value.jobs||[]:[];
      const a=approvals.status==="fulfilled"?approvals.value.approvals||[]:[];
      const i=integrations.status==="fulfilled"?integrations.value.integrations||[]:[];
      const p=promotions.status==="fulfilled"?promotions.value.promotion_requests||[]:[];
      state.integrations=i;
      const activeStates=["queued","running","blocked","pending","awaiting_input"];
      const activeTasks=t.filter(x=>activeStates.includes(String(x.state||"").toLowerCase()));
      const activeJobs=j.filter(x=>activeStates.includes(String(x.state||"").toLowerCase()));
      const oldTasks=t.filter(x=>!activeTasks.includes(x));
      const oldJobs=j.filter(x=>!activeJobs.includes(x));
      state.history={tasks:oldTasks,jobs:oldJobs};
      setStat("stat-tasks",activeTasks.length); setStat("stat-jobs",activeJobs.length);
      setStat("stat-approvals",a.filter(x=>x.status==="pending").length); setStat("stat-integrations",i.length);
      $("tasks-body").innerHTML=activeTasks.length?activeTasks.map(x=>'<tr><td><strong>'+esc(short(x.task?.objective||x.objective,100))+'</strong><div class="item-meta">'+esc(x.task?.task_id||x.task_id||"")+'</div></td><td>'+esc(x.assigned_worker_id||"Unassigned")+'</td><td><span class="status '+statusClass(x.state)+'">'+esc(x.state)+'</span></td><td>'+esc(date(x.updated_at))+'</td></tr>').join(""):'<tr><td colspan="4" class="empty">No active specialist tasks. Start a new build above.</td></tr>';
      $("jobs-list").innerHTML=activeJobs.length?activeJobs.map(x=>{
        const outcomes=x.outcomes||[];
        const taskIds=(x.task_ids&&x.task_ids.length?x.task_ids:outcomes.map(o=>o.task_id).filter(Boolean));
        const details=outcomes.map(o=>{
          const summary=o.result?.summary||o.reason||(o.result?.blockers||[]).join("; ");
          return '<div>'+esc(o.worker_id||o.task_id)+': <span class="status '+statusClass(o.state)+'">'+esc(o.state)+'</span>'+(summary?' ? '+esc(short(summary,220)):'')+(o.qa?.status?' ? QA '+esc(o.qa.status):'')+'</div>';
        }).join("");
        return '<article class="item"><div class="item-main"><div class="item-title">'+esc(x.job_type||"tasks")+' ? '+esc(x.job_id)+'</div><div class="item-meta">Tasks: '+esc(taskIds.join(", "))+'<br>Updated: '+esc(date(x.updated_at||x.created_at))+(x.error?'<br>Issue: '+esc(x.error):"")+'</div>'+(details?'<div class="item-meta">'+details+'</div>':'')+'</div><span class="status '+statusClass(x.state)+'">'+esc(x.state)+'</span></article>';
      }).join(""):'<p class="empty">No active execution jobs. Previous jobs are kept in the library below.</p>';
      $("history-count").textContent="("+oldJobs.length+" jobs ? "+oldTasks.length+" tasks)";
      $("history-jobs").innerHTML=oldJobs.length?oldJobs.map(x=>{
        const outcomes=(x.outcomes||[]).map(o=>'<div>'+esc(o.worker_id||o.task_id)+': <span class="status '+statusClass(o.state)+'">'+esc(o.state)+'</span>'+(o.reason?' ? '+esc(short(o.reason,180)):'')+(o.result?.summary?' ? '+esc(short(o.result.summary,180)):'')+'</div>').join("");
        return '<article class="item"><div class="item-main"><div class="item-title">'+esc(x.metadata?.objective||x.job_type||"Previous job")+'</div><div class="item-meta">'+esc(x.job_id)+' ? '+esc(date(x.created_at))+' ? '+esc(x.state)+(x.error?' ? '+esc(x.error):"")+'</div>'+(outcomes?'<div class="item-meta">'+outcomes+'</div>':'')+'</div><span class="status '+statusClass(x.state)+'">'+esc(x.state)+'</span></article>';
      }).join(""):'<p class="empty">No previous jobs yet.</p>';
      $("history-tasks").innerHTML=oldTasks.length?oldTasks.slice().reverse().map(x=>'<article class="item"><div class="item-main"><div class="item-title">'+esc(short(x.task?.objective||x.objective||"Specialist task",180))+'</div><div class="item-meta">'+esc(x.task?.task_id||x.task_id||"")+' ? '+esc(x.assigned_worker_id||"Unassigned")+' ? '+esc(date(x.updated_at))+'</div>'+(x.result?.summary?'<div class="item-meta">'+esc(short(x.result.summary,300))+'</div>':'')+'</div><span class="status '+statusClass(x.state)+'">'+esc(x.state)+'</span></article>').join(""):'<p class="empty">No previous tasks yet.</p>';
      $("approvals-list").innerHTML=a.length?a.map(x=>'<article class="item"><div class="item-main"><div class="item-title">'+esc(x.capability)+' ? '+esc(x.request_id)+'</div><div class="item-meta">Task: '+esc(x.task_id)+' ? Worker: '+esc(x.worker_id)+'<br>Created: '+esc(date(x.created_at))+' ? Expires: '+esc(date(x.expires_at))+(x.reason?'<br>'+esc(x.reason):"")+'</div></div><div class="item-actions"><span class="status '+statusClass(x.status)+'">'+esc(x.status)+'</span>'+(x.status==="pending"?'<button class="button primary" data-approval="'+esc(x.request_id)+'" data-decision="true">Approve</button><button class="button" data-approval="'+esc(x.request_id)+'" data-decision="false">Reject</button>':"")+'</div></article>').join(""):'<p class="empty">No approval requests.</p>';
      $("integrations-list").innerHTML=i.length?i.map(x=>'<article class="item"><div class="item-main"><div class="item-title">'+esc(x.integration_id)+' ? '+esc(x.branch||"integration branch")+'</div><div class="item-meta">Commit: '+esc(x.commit_sha||"?")+'<br>Workspace groups: '+esc((x.included_groups||[]).join(", "))+'<br>'+esc(x.reason||"")+'</div></div><div class="item-actions"><span class="status '+statusClass(x.status)+'">'+esc(x.status)+'</span>'+(x.download_url?'<button class="button primary" data-download-integration="'+esc(x.integration_id)+'">Download ZIP</button>':"")+(x.status==="awaiting_qa"?'<button class="button" data-qa="'+esc(x.integration_id)+'">Run QA?</button><button class="button" data-promote="'+esc(x.integration_id)+'">Request promotion</button>':"")+'</div></article>').join(""):'<p class="empty">No integration branches yet.</p>';
      $("promotions-list").innerHTML=p.length?p.map(x=>'<article class="item"><div class="item-main"><div class="item-title">'+esc(x.request_id)+' ? '+esc(x.integration_id)+'</div><div class="item-meta">Commit: '+esc(x.commit_sha)+' ? Target: '+esc(x.target_branch)+'<br>QA run: '+esc(x.qa_run_id)+' ? Approver: '+esc(x.promoted_by||"Pending")+'</div></div><div class="item-actions"><span class="status '+statusClass(x.status)+'">'+esc(x.status)+'</span>'+(x.status==="pending"?'<button class="button primary" data-execute-promotion="'+esc(x.request_id)+'">Execute approved promotion</button>':"")+'</div></article>').join(""):'<p class="empty">No promotion requests yet.</p>';
      const pr=projects.status==="fulfilled"?projects.value.projects||[]:[];
      if(projects.status==="rejected") notice(projects.reason.message,true);
      $("projects-list").innerHTML=pr.length?pr.map(x=>'<article class="item"><div class="item-main"><div class="item-title">'+esc(x.project_id)+'</div><div class="item-meta">Branch: '+esc(x.branch)+' ? Base: '+esc(x.base_ref)+'<br>Status: '+esc(x.status)+' ? Changed files: '+esc((x.changed_files||[]).length)+'</div></div><div class="item-actions"><span class="status '+statusClass(x.status)+'">'+esc(x.status)+'</span><button class="button primary" data-download-project="'+esc(x.project_id)+'">Download ZIP</button></div></article>').join(""):'<p class="empty">No generated projects yet. Completed build work will appear here.</p>';
      $("last-updated").textContent="Updated "+new Date().toLocaleTimeString();
    } finally { state.refreshing=false; }
  }
  $("connect-form").addEventListener("submit",async e=>{e.preventDefault();state.base=$("api-url").value.trim()||location.origin;state.token=$("api-token").value.trim();try{await api("/health");state.connected=true;$("connection-panel").classList.add("hidden");$("connection-label").textContent="API connected";notice("Connected. Live BCS workspace data loaded.");await refresh();}catch(err){state.connected=false;notice(err.message,true);}});
  $("chat-form").addEventListener("submit",async e=>{
    e.preventDefault();
    if(!state.connected)return notice("Connect to the BCS API first.",true);
    const message=$("chat-message").value.trim();
    if(!message)return;
    const btn=$("chat-submit");btn.disabled=true;btn.textContent="Thinking…";
    try{
      const data=await api("/v1/chat",{method:"POST",body:JSON.stringify({message})});
      $("chat-result").textContent=data.reply||"BCS returned an empty response.";
      $("chat-result").classList.remove("hidden");
      $("chat-message").value="";
    }catch(err){notice(err.message,true);}
    finally{btn.disabled=false;btn.textContent="Ask BCS";}
  });
  $("refresh").addEventListener("click",()=>refresh().catch(e=>notice(e.message,true)));
  $("export-history").addEventListener("click",()=>{
    const payload={exported_at:new Date().toISOString(),source:"BCS previous tasks library",...state.history};
    const blob=new Blob([JSON.stringify(payload,null,2)],{type:"application/json"});
    const url=URL.createObjectURL(blob);const link=document.createElement("a");link.href=url;link.download="BCS-Previous-Tasks-Library.json";document.body.appendChild(link);link.click();link.remove();URL.revokeObjectURL(url);
  });
  $("build-form").addEventListener("submit",async e=>{e.preventDefault();if(!state.connected)return notice("Connect to the BCS API first.",true);const btn=$("build-submit");btn.disabled=true;btn.textContent="BRAIN is planning…";try{const criteria=$("criteria").value.split("\n").map(x=>x.trim()).filter(Boolean);const data=await api("/v1/builds",{method:"POST",body:JSON.stringify({objective:$("objective").value.trim(),acceptance_criteria:criteria})});$("build-result").innerHTML='<strong>Build accepted into the background queue.</strong><br>BCS will plan, execute specialists, review, integrate and prepare delivery without keeping this page request open.<br>Job: '+esc(data.job?.job_id)+'<br>Planning: '+esc(data.planning||"queued")+'<br>Status: '+esc(data.status_url);$("build-result").classList.remove("hidden");$("objective").value="";$("criteria").value="";await refresh();}catch(err){notice(err.message,true);}finally{btn.disabled=false;btn.textContent="↑";}});
  document.addEventListener("click",async e=>{const b=e.target.closest("button");if(!b)return;try{
    if(b.dataset.approval){const reason=prompt("Optional reason for this decision:")||"";await api("/v1/approvals/"+encodeURIComponent(b.dataset.approval)+"/decision",{method:"POST",body:JSON.stringify({approved:b.dataset.decision==="true",reason})});notice("Approval decision recorded.");await refresh();}
    if(b.dataset.qa){const profile=prompt("Enter the server-configured QA profile ID:");if(!profile)return;const result=await api("/v1/integrations/"+encodeURIComponent(b.dataset.qa)+"/qa",{method:"POST",body:JSON.stringify({profile_id:profile})});notice("QA queued. Job: "+result.job.job_id);await refresh();}
    if(b.dataset.promote){const result=await api("/v1/integrations/"+encodeURIComponent(b.dataset.promote)+"/promotion-requests",{method:"POST"});notice("Promotion approval request created: "+result.approval.request_id);await refresh();}
    if(b.dataset.executePromotion){if(!confirm("Execute this already-approved fast-forward to development? main will not be changed."))return;await api("/v1/integration-promotions/"+encodeURIComponent(b.dataset.executePromotion)+"/execute",{method:"POST"});notice("Development promotion completed.");await refresh();}
    if(b.dataset.downloadIntegration){
      const integrationId=b.dataset.downloadIntegration;
      const response=await fetch(state.base.replace(/\/$/,"")+"/v1/integrations/"+encodeURIComponent(integrationId)+"/download",{headers:{"Authorization":"Bearer "+state.token}});
      if(!response.ok){const data=await response.json().catch(()=>({}));throw new Error(data.detail||("Download failed ("+response.status+")"));}
      const blob=await response.blob();const url=URL.createObjectURL(blob);const link=document.createElement("a");link.href=url;link.download=integrationId.replace(/[^a-zA-Z0-9_-]+/g,"-")+".zip";document.body.appendChild(link);link.click();link.remove();URL.revokeObjectURL(url);notice("Integration ZIP download started.");
    }
    if(b.dataset.downloadProject){
      const response=await fetch(state.base.replace(/\/$/,"")+"/v1/projects/"+encodeURIComponent(b.dataset.downloadProject)+"/download",{headers:{"Authorization":"Bearer "+state.token}});
      if(!response.ok){const data=await response.json().catch(()=>({}));throw new Error(data.detail||("Download failed ("+response.status+")"));}
      const blob=await response.blob();const url=URL.createObjectURL(blob);const link=document.createElement("a");link.href=url;link.download=b.dataset.downloadProject.replace(/[^a-zA-Z0-9_-]+/g,"-")+".zip";document.body.appendChild(link);link.click();link.remove();URL.revokeObjectURL(url);notice("Project ZIP download started.");
    }
  }catch(err){notice(err.message,true);}});
  $("sidebar-toggle").addEventListener("click",()=>{$("app-shell").classList.toggle("sidebar-collapsed");});
  $("connection-shortcut").addEventListener("click",()=>{$("connection-panel").classList.remove("hidden");$("connection-panel").scrollIntoView({behavior:"smooth",block:"center"});});
  $("objective").addEventListener("keydown",e=>{if((e.ctrlKey||e.metaKey)&&e.key==="Enter"){$("build-form").requestSubmit();}});
  $("build-form").addEventListener("submit",()=>{$("build-result").classList.remove("hidden");$("build-result").textContent="BCS has received your build request. Planning and execution status will appear here and in Activity & projects.";});
  $("api-url").value=location.origin;
  refresh();
  setInterval(()=>{if(state.connected&&!state.refreshing)refresh().catch(()=>{});},10000);
})();