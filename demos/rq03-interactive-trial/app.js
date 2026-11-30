"use strict";
const $ = (id) => document.getElementById(id);
let current = null;
let busy = false;
const opId = () => crypto.randomUUID();
function setText(id, value) { $(id).textContent = value; }
function toolLabel(name) {
  return ({read_prior_wait:"旧待機を読む",read_current_numbers:"模擬数値を読む",read_latest_hold:"直前の業務保留を読む",read_second_human_evidence:"二件目の人役証拠を読む",read_prior_resumption:"前回の再判断を読む",read_third_human_evidence:"三件目の人役証拠を読む",read_remaining_checks:"残条件を読む"})[name] || name;
}
function realFailureText(attempt) {
  const kind = attempt.result.failureCode;
  if (kind === "model_connection") return "局所モデルに接続できず、判断未保存。依頼と人役証拠は保存済みです。接続復旧後、「局所実モデルで再判断」を押してください。";
  if (kind === "model_timeout") return "局所モデルが時間内に応答せず、判断未保存。保存状態を読戻し、モデルの状態を確認してから再判断してください。";
  if (kind === "model_version") return "局所モデルの版が一致せず、判断未保存。指定版を確認してから再判断してください。";
  return `${attempt.result.error || "実モデルの判断は未保存です。"} 保存状態を読戻して確認してください。`;
}
async function json(url, body) {
  const res = await fetch(url, {method: body ? "POST" : "GET", credentials:"same-origin", headers:body?{"Content-Type":"application/json"}:{}, body:body?JSON.stringify(body):undefined, cache:"no-store"});
  const value = await res.json();
  return {status:res.status, value};
}
function paint(data) {
  current = data;
  setText("deployment-eyebrow", data.presentation.eyebrow);
  setText("deployment-service", `${data.classification.data}・${data.classification.human}。${data.classification.model}。${data.classification.service}`);
  setText("deployment-next-gate", data.nextGate);
  setText("deployment-notice", data.presentation.notice);
  const request = !!data.request, human = !!data.thirdEvidence, real = !!data.realDecision;
  const mock = [...data.attempts].reverse().find(a=>a.kind==="fixed_mock_not_model" && a.http_status===200);
  const failed = [...data.attempts].reverse().find(a=>a.kind==="new_local_real_model" && a.http_status!==201);
  const unfinished = [...data.attempts].reverse().find(a=>a.kind==="new_local_real_model_started" && !data.attempts.some(b=>(b.kind==="new_local_real_model" || b.kind==="new_local_real_model_interrupted") && b.operation_id===a.operation_id));
  const interrupted = data.realRunState === "interrupted_restart_available";
  const running = data.realRunState === "running";
  const savedNeedsReconciliation = data.realRunState === "saved_result_needs_reconciliation";
  const savedFinalizing = data.realRunState === "saved_result_finalizing";
  setText("evaluation-state", real ? "局所実モデルの判断を保存・読戻し済み" : human ? "合成確認済み・Agentの判断待ち" : request ? "依頼保存済み・合成人役の確認待ち" : "固定依頼の開始待ち");
  setText("request-state", request ? "依頼を隔離SQLiteへ保存済み（先行二件は固定合成seed）" : "開始前");
  setText("human-state", human ? `合成人役の三件目を別行保存：${data.thirdEvidence.checkLabel}` : request ? "合成人役の確認待ち" : "依頼開始待ち");
  setText("agent-state", savedFinalizing ? "判断行を保存済みです。終了記録を処理中です。" : savedNeedsReconciliation ? "判断行は保存済みです。旧操作の結果確認で終了記録を補います。再推論は行いません。" : real ? "局所実モデルの提出をアプリが照合し、別行へ保存済み" : running ? "局所実モデルで判断中です。保存状態を読戻して確認してください。" : interrupted ? "前回のプロセスが中断しました。判断行は未保存です。新しい操作IDで再判断できます。" : unfinished ? "前回の実行結果を確認中です。" : failed ? realFailureText(failed) : mock ? "固定/mockで七つの読取手順を表示。実モデル判断行は未保存" : human ? "三件目証拠あり。Agent再判断待ち" : "人役の証拠待ち");
  setText("evidence-count", `${data.business.syntheticEvidenceInputCount}件・未入力${data.business.syntheticUnfilledCheckCount}件`);
  setText("real-human-count", `${data.business.realEmployeeCheckCount}件`);
  setText("business-actions", `採用${data.business.candidateAdopted ? "あり" : "なし"}・顧客送信${data.business.customerSent ? "あり" : "なし"}・見積${data.business.quoteIssued ? "あり" : "なし"}・受注${data.business.orderRegistered ? "あり" : "なし"}`);
  setText("voltage", `${Number(data.business.observedHighV).toFixed(1)}V / ${Number(data.business.trialUpperV).toFixed(1)}V`);
  $("start-request").disabled = busy || request;
  $("save-human").disabled = busy || !request || human || !$("confirm-human").checked;
  $("run-real").disabled = busy || !human || (real && !savedNeedsReconciliation) || running || !data.realModelEnabled;
  $("run-real").textContent = savedNeedsReconciliation ? "保存済み判断を確認" : interrupted ? "局所実モデルで中断後に再判断" : "局所実モデルで再判断";
  $("run-mock").disabled = busy || !human || real;
  const selected = real ? data.realDecision : mock ? mock.result : null;
  const events = real ? selected.agentEvents.filter(e=>e.kind==="tool_read").map(e=>e.toolName) : mock ? selected.toolReads.map(e=>e.toolName) : [];
  $("tool-list").replaceChildren(...events.map((name)=>{const li=document.createElement("li");li.textContent=toolLabel(name);return li;}));
  const submissions = real ? selected.agentEvents.filter(e=>e.kind==="submission_rejected" || e.kind==="submission") : [];
  $("submission-review").hidden = !submissions.length;
  $("submission-events").replaceChildren(...submissions.map((event)=>{
    const li=document.createElement("li");
    li.className=event.kind==="submission_rejected" ? "review-rejected" : "review-accepted";
    li.textContent=event.kind==="submission_rejected"
      ? `Agentの提出を保存前に拒否。${event.path ? `不一致項目：${event.path}。` : "不一致項目は保存イベントにありません。"}判断行は増えませんでした。`
      : "後続の提出を照合して受理し、判断行へ保存しました。";
    return li;
  }));
  setText("numeric-review",real
    ? `保存した最終判断：模擬高値${Number(data.business.observedHighV).toFixed(1)}Vは試験上限${Number(data.business.trialUpperV).toFixed(1)}Vを${selected.structuredDecision.highAboveTrialUpper ? "超える" : "超えない"}。`
    : "");
  setText("decision-sha", real ? selected.rowSha256 : "実モデル判断行なし");
  setText("result-origin", real ? "局所実モデルの構造化判断をアプリが照合。返答文はアプリが構成しました。" : mock ? "固定/mockの手順表示です。Agent推論と判断行保存は行っていません。" : "Agentの提出と保存状態を待っています。");
  setText("response-text", selected ? selected.responseText : "返答はまだありません。");
  if (!real && !data.realModelEnabled) $("run-real").title="rootが局所実モデル利用を指定した起動で有効になります";
}
async function load() {
  setText("readback-state","別GETで保存状態を確認しています…");
  try {
    const out = await json("api/state");
    if (out.status!==200) throw Error(out.value.error || `HTTP ${out.status}`);
    paint(out.value);
    setText("readback-state", `別GETで読戻し済み：${new Date().toLocaleTimeString("ja-JP")}`);
  } catch(e) { setText("readback-state",`読戻し失敗：${e.message}`); }
}
async function act(path, payload, messageId) {
  if (busy) return;
  busy=true; if(current) paint(current);
  setText(messageId,"保存・照合中です…");
  let failure = "";
  try {
    const out=await json(path,payload);
    if(out.status>=400) failure=`HTTP ${out.status}：${out.value.error || "保存できませんでした"}`;
    else setText(messageId,`HTTP ${out.status}：操作結果を別GETで確認します。`);
  } catch(e) { failure=`通信失敗：${e.message}`; }
  busy=false;
  await load();
  $("operation-error").hidden = !failure;
  setText("operation-error", failure);
}
$("confirm-human").addEventListener("change",()=>{if(current)paint(current)});
$("start-request").addEventListener("click",()=>act("api/request",{requestText:$("fixed-request").textContent,operationId:opId()},"request-state"));
$("save-human").addEventListener("click",()=>act("api/human",{confirmSynthetic:true,operationId:opId()},"human-state"));
$("run-real").addEventListener("click",()=>{
  const pending = [...current.attempts].reverse().find(a=>a.kind==="new_local_real_model_started" && !current.attempts.some(b=>(b.kind==="new_local_real_model" || b.kind==="new_local_real_model_interrupted") && b.operation_id===a.operation_id));
  const operationId = current.realRunState === "saved_result_needs_reconciliation" && pending ? pending.operation_id : opId();
  act("api/agent/real",{thirdEvidenceRowSha256:current.thirdEvidence.rowSha256,operationId},"agent-state");
});
$("run-mock").addEventListener("click",()=>act("api/agent/mock",{thirdEvidenceRowSha256:current.thirdEvidence.rowSha256,operationId:opId()},"agent-state"));
$("reload-state").addEventListener("click",load);
load();
