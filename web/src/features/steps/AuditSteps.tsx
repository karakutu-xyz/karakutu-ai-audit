import type { Run, RunStory, Step } from "../../types";
import { duration } from "../../format";
import { StatusChip } from "../../components/StatusChip";
import { Json } from "../../components/Json";
import { evidenceSummary, record } from "./evidenceSummary";

/** The step that ended a finished audit early. A full audit has none: its verdict weighs
 * everything the steps found. */
function endingStep(run: Run | null) {
  if (run?.status !== "succeeded") return null;
  // A live original page ends the audit at the source step, without a field of its own.
  return run.output?.short_circuited_at
    ?? (run.verdict === "NOT_REMOVED" ? "source" : null);
}

/** The messages sent to the model in each call, as text a person can read. */
function prompts(step: Step) {
  return step.model_calls.map((call) => {
    const messages = record(call.request).messages;
    return (Array.isArray(messages) ? messages : []).map(record).map(({ role, content }) =>
      `${role}:\n${typeof content === "string" ? content.trim()
        : JSON.stringify(content, null, 2)}`).join("\n\n");
  });
}

function RawData({ step }: { step: Step }) {
  const calls = step.model_calls.length;
  return (
    <details className="step-details">
      <summary>Prompts and raw data</summary>
      <p className="help">
        Took {duration(step.duration_ms)} · {calls
          ? `${calls} model ${calls === 1 ? "call" : "calls"} · ${
            step.model?.trim() || "model not recorded"}`
          : "no model call"}
      </p>
      <div className="step-raw">
        {prompts(step).map((text, index) => text && <Json key={index} value={text}
          label={calls > 1 ? `Prompt ${index + 1} of ${calls}` : "Prompt"} />)}
        <Json value={step.output} label="Result" />
        <Json value={step.input} label="Input" />
        {!!step.evidence?.length && <Json value={step.evidence} label="Requests and answers" />}
        {calls > 0 && <Json value={step.model_calls} label="Model calls" />}
      </div>
    </details>
  );
}

function StepDetails({ step }: { step: Step }) {
  const evidence = evidenceSummary(step);
  if (!evidence.length) return <RawData step={step} />;
  return (
    <details className="step-details">
      <summary>Evidence ({evidence.length})</summary>
      <ul className="step-evidence">
        {evidence.map((item, index) => (
          <li key={index}>
            {item.url ? <a href={item.url} target="_blank"
              rel="noopener noreferrer">{item.text}</a> : item.text}
            {item.quote && <>: <q>{item.quote}</q></>}
          </li>
        ))}
      </ul>
      <RawData step={step} />
    </details>
  );
}

/** The one view of an audit's steps, for the article and the run page. It takes titles, order
 * and sentences from the run's own summary, so a new step type needs no change here. */
export function AuditSteps({ summary, run }: { summary: RunStory; run: Run | null }) {
  const ending = endingStep(run);
  const active = !run || ["queued", "running"].includes(run.status);
  return (
    <section className="ruled-section" aria-labelledby="audit-steps-title">
      <h2 id="audit-steps-title">What the audit did</h2>
      <ol className="audit-steps">
        {summary.steps.map((step, index) => {
          const stored = run?.steps.find((item) => item.name === step.name);
          const idle = ["skipped", "pending"].includes(step.status);
          return (
            <li key={step.name} className={`step${step.name === ending ? " ending"
              : idle ? " idle" : ""}`}>
              <span className="step-number" aria-hidden="true">{index + 1}</span>
              <div className="step-name">
                <h3>{step.title}</h3>
                {step.name === ending && <span className="chip step-decided">
                  Verdict decided here</span>}
                {step.status !== "completed" && <StatusChip status={
                  step.status === "pending" && !active ? "not_run" : step.status} />}
              </div>
              <div className="step-found">
                {step.line && <p>{step.line}</p>}
                {!idle && stored && <StepDetails step={stored} />}
              </div>
            </li>
          );
        })}
      </ol>
    </section>
  );
}
