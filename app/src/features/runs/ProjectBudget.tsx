import { useId, useState } from "react";
import { api } from "../../api/client";
import type {
  BudgetApproval,
  ProjectBudget,
  TranslationJob,
} from "../../api/contracts";
import { useApplication } from "../../app/ApplicationProvider";
import { useAction } from "../../state/useAction";
import { useOnChange } from "../../state/useOnChange";
import { ActionRow } from "../../ui/ActionList";
import { Button } from "../../ui/Button";
import { Message } from "../../ui/Feedback";
import { CheckField, FieldRow } from "../../ui/FieldRow";
import { Notice } from "../../ui/Notice";
import { budgetEntry, canUseBudget } from "./budget";

const dollars = (amount: number) =>
  amount > 0 && amount < 0.0001
    ? "<$0.0001"
    : "$" +
      amount.toLocaleString("en-US", {
        minimumFractionDigits: 2,
        maximumFractionDigits: 4,
      });

function totals(budget: ProjectBudget) {
  return [
    dollars(budget.remaining) + " left of " + dollars(budget.limit_cents / 100),
    dollars(budget.spent) + " spent",
    budget.reserved > 0 && dollars(budget.reserved) + " reserved",
  ]
    .filter(Boolean)
    .join(" · ");
}

/** A budget survives leaving the approval screen, including a pause.
 * Only its own project and its current authorization can change it. */
export function BudgetStatus({ projectId }: { projectId: string }) {
  const app = useApplication();
  const budget =
    app.snapshot?.application.project?.id === projectId
      ? app.snapshot.budget
      : null;
  const action = useAction({ observer: app });
  useOnChange(budget?.id, action.clear);
  if (!budget) return null;
  const paused = budget.status === "paused";
  const revoked = budget.status === "revoked";
  return (
    <ActionRow
      title={`Project budget · ${budget.status}`}
      description={
        <>
          {totals(budget)}
          <br />
          {budget.scope}
          {budget.retry_uncertain &&
            !revoked &&
            " · Lost Live replies up to $0.05 may be retried once."}
          {budget.reason && (
            <>
              <br />
              {budget.reason}
            </>
          )}
          {!revoked && (
            <>
              <br />
              Revoking stops new spending under this budget. Reserved or
              in-flight requests may still be billed.
            </>
          )}
        </>
      }
    >
      {paused && (
        <Button
          disabled={action.busy}
          pending={action.busy && action.key === "resume"}
          onClick={() =>
            void action.run(
              () => api.translation.resumeBudget(projectId, budget.id),
              "",
              "resume",
            )
          }
        >
          Resume budget
        </Button>
      )}
      {!revoked && (
        <Button
          disabled={action.busy}
          pending={action.busy && action.key === "revoke"}
          onClick={() =>
            void action.run(
              () => api.translation.revokeBudget(projectId, budget.id),
              "",
              "revoke",
            )
          }
        >
          Revoke budget
        </Button>
      )}
      {action.error && <Message message={action.error} />}
    </ActionRow>
  );
}

export type BudgetChoice = {
  label?: string;
  disabled?: boolean;
  approval?: BudgetApproval;
};

/** The same spending decision on Progress and in a strip's dialog. Nothing
 * typed or checked here carries into a new quote or project. */
export function useBudgetChoice(
  run: TranslationJob | undefined,
  inline = false,
) {
  const { snapshot } = useApplication();
  const budget = snapshot?.budget;
  const id = useId();
  const [entry, setEntry] = useState<{ amount: string; retry: boolean } | null>(
    null,
  );
  useOnChange(
    `${snapshot?.application.project?.id}:${run?.id}:${run?.approval_token}:${budget?.id}:${budget?.status}`,
    () => setEntry(null),
  );
  if (!run?.quote || run.preparing || run.approved || !canUseBudget(run))
    return {};
  if (budget && budget.status !== "revoked") {
    const covered = run.covered_by_budget && budget.status === "active";
    return {
      disabled: !covered,
      fields: !((covered || budget.status === "paused") && inline) && (
        <Notice tone={covered ? undefined : "warning"}>
          {!inline && `Project budget · ${totals(budget)}. `}
          {covered
            ? "This estimate is covered."
            : budget.status === "paused"
              ? "Resume or revoke the paused budget in Project › Status."
              : "This estimate is outside the budget. Revoke it in Project › Status to approve a new one."}
        </Notice>
      ),
    };
  }
  if (run.quote.cost <= 0) return {};
  const retryAvailable = run.supports_uncertain_retry === true;
  const { approval, warning } = entry
    ? budgetEntry(entry.amount, run.quote.cost, retryAvailable && entry.retry)
    : {};
  return {
    approval,
    disabled: !!warning,
    label: entry
      ? approval
        ? `Approve ${dollars(approval.limit_cents / 100)} budget`
        : "Approve budget"
      : undefined,
    fields: (
      <div className="budget-review">
        <CheckField
          id={id}
          label="Set a project budget"
          description={
            entry
              ? "Approve this run, later translations and automatic retries for this project with the same method and API settings. Revoke anytime in Project › Status."
              : undefined
          }
          checked={!!entry}
          onChange={(enabled) =>
            setEntry(enabled ? { amount: "", retry: false } : null)
          }
        />
        {entry && (
          <>
            <FieldRow
              id={id + "-amount"}
              label="Total budget (USD)"
              help="Allow room for retries and extra tokens. DazedTL checks estimated costs before sending. Your provider may charge more."
              note={warning}
            >
              {(props) => (
                <input
                  {...props}
                  type="text"
                  inputMode="decimal"
                  aria-invalid={(!!entry.amount && !!warning) || undefined}
                  value={entry.amount}
                  onChange={(event) =>
                    setEntry({ ...entry, amount: event.target.value })
                  }
                />
              )}
            </FieldRow>
            {retryAvailable ? (
              <CheckField
                id={id + "-retry"}
                label="Retry lost Live replies once"
                description="A request estimated at $0.05 or less may be billed twice if the reply is lost. Both attempts count against the budget."
                checked={entry.retry}
                onChange={(retry) => setEntry({ ...entry, retry })}
              />
            ) : (
              run.mode === "live" && (
                <Notice>
                  Lost Live replies on this connection need manual review before
                  retrying.
                </Notice>
              )
            )}
          </>
        )}
      </div>
    ),
  };
}
