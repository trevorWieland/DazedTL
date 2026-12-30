import type { BudgetApproval, TranslationJob } from "../../api/contracts.ts";

/** Sending lines declined in Assistant only always needs approval for
 * that specific estimate, even with an active budget. */
export const canUseBudget = (run: Pick<TranslationJob, "finishes">) =>
  !run.finishes;

/** Empty and invalid entries never fall back to approving just the quote.
 * Read the cents as digits, so a dollar amount can't round up silently. */
export function budgetEntry(
  amount: string,
  estimate: number,
  retryUncertain: boolean,
): { approval?: BudgetApproval; warning?: string } {
  const match = /^(\d+)(?:\.(\d{1,2}))?$/.exec(amount.trim());
  const cents = match && Number(match[1] + (match[2] ?? "").padEnd(2, "0"));
  if (!cents || cents > 100_000_000)
    return {
      warning: "Enter $0.01 to $1,000,000 with up to two decimal places.",
    };
  if (cents / 100 < estimate)
    return { warning: "The budget must cover the full estimate." };
  return { approval: { limit_cents: cents, retry_uncertain: retryUncertain } };
}
