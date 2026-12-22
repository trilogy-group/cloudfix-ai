# Historical cost illustration and requested economics

Read this only when the customer asks for the historical cost illustration or for an assessment of supplied resource cost facts. A technical assessment never needs it.

Nothing here produces an established saving. The finder's own savings output is zero because savings tracking is disabled; the 65% figure is a model over one billing week. Both go in `details.historical_cur_illustration`, never in `costs.annual_savings`, `first_year_savings` or `totals`. `references/assessment-guide.md` ("Pricing modes and costs") fixes the field names. Save the supplied facts as `evidence/supplied-costs.json` and the arithmetic as `evidence/calculations.json`, keyed by distribution ID.

## Modes

- **Supplied resource:** trust caller-supplied `resourceId`, `awsAccount`, `awsRegion`, `resourceName`, `annualCost`, `publicAnnualCost`, `annualSavings`, `dataTransferred` with their currency, period and provenance. These are input-owned facts. Do not recompute an already supplied estimate from rounded annual cost or overwrite it to force 65%. Explain any supplied qualifications. In the script's costs file, `finalized_recommendations` needs `lookup_complete` (true or false) beside it, and each record is `{resourceId, finderId, savingsFinalizedAt}`: two required strings and an ISO 8601 time, which is null or absent for a recommendation that is not finalized. A malformed record is refused, also when `lookup_complete` is false.
- **Incomplete economics:** evaluate supported technical checks, leave missing financial facts unknown, and identify what is needed for a complete assessment. Do not substitute account-wide billing charges, public pricing, bytes times a guessed rate, or a remembered discount.

## The two savings values

**The source has two distinct savings values.** The finder stores its 65% estimate ("The finder's model" below) in **`resource.annualSavings`**. The base validator initializes **`native_equivalent_projection.annualSavings` to `0`**, and this finder never copies the input estimate into it. Preserve both. A technically approved distribution can therefore have a positive model estimate and **zero native final savings**. Report the latter as the source's output, not proof of no physical saving; report the former as an unverified model estimate, not measured or native-final savings. Do not copy the historical estimate into final savings or characterize zero as a defect. Actual cost reduction depends on traffic compressibility, requests/content already compressed, cache behavior and the customer's pricing plan; this skill does not measure those factors.

## The finder's model

The finder computes the supplied fields from one billing week of the distribution's CloudFront `Data Transfer` cost, `date_trunc('week', asOf - 8 days)` to `date_trunc('week', asOf - 1 day)`. `date_trunc('week',...)` starts Monday at 00:00 UTC, so this is not a rolling seven-day window: on 2026-11-17 it is `[2026-11-09,2026-11-16)`; on Monday 2026-11-16 it is `[2026-11-02,2026-11-09)`. With `C` the week's net cost (the unblended cost only where no net cost is given), `P` its public on-demand cost and `U` its usage amount:

```text
annualized_amortized_cost = ROUND(C / 7 * 365, 2)
annualized_public_cost    = ROUND(P / 7 * 365, 2)
estimated_savings         = ROUND(0.65 * C / 7 * 365, 2)
data_transferred         = U * 4.36
```

ROUND here rounds to two decimal places, with half values away from zero. A net cost of `0` is present and does not fall back to the unblended cost. `estimated_savings` is calculated independently of the rounded annual cost: `C=0.03` gives annual cost `1.56` and estimate `1.02`; 65% of the rounded `1.56` would incorrectly give `1.01`. The factor `4.36` is a weekly-to-monthly usage projection in billing usage units, not GB. The model applies 65% to all of the week's Data Transfer cost, without measuring compressibility, traffic shares or effective savings under a pricing plan; a week with partial billing coverage is still divided by seven.

The finder maps the two annualized fields to `annualCost`/`publicAnnualCost`, `estimated_savings` to `annualSavings` and `data_transferred` to `dataTransferred`, with unary numeric conversion (`+`), not additional rounding. Its native discovery keeps only distributions whose `annualized_amortized_cost` is strictly greater than the tenant's `resourceCostThreshold` (stage 1 of `guided.md`), and only regions in its environment's `AVAILABLE_REGIONS` plus literal `global` (by default `us-east-1` plus `global`); a blank region is not automatically global. Without the supplied tenant settings, do not claim identical discovery; complete explicit resource input does not require reproducing it. Preserve raw missing or malformed supplied values, and any resulting zero or nonfinite projection, as a data-quality issue; never present a coerced missing input as a measured zero.

## Rule 4 and the financial summary

Once `annualCost` is established, evaluate `MaximumSavings` as `references/checks.md` defines it and record its result in `checks`.

Record per resource, in `details.historical_cur_illustration`: justified current annual cost, separately named `source_cur_estimated_annual_savings` (resource.annualSavings) and `native_final_annual_savings` (zero), cost basis/currency/window, public cost and monthly projected usage when supplied, and complete expressions/provenance.

Missing source estimate cannot be reconstructed exactly from rounded annual cost. If requested economics lack the source estimate or annual cost, financial assessment is incomplete even when technical eligibility is known. In `technical_only` mode a missing estimate is not a blocker or an invented financial pass. Preserve missing context fields as unknown. There is no native new-cost result; an optional arithmetic illustration must identify which savings value it subtracts.

## Totals

Report technical candidate counts independently of billing. Sum monetary amounts only for compatible fully assessed eligible resources; keep native-final totals and modeled 65%-estimate totals separately named and identify every excluded count/amount. Label native zero as disabled savings tracking and historical 65% totals as unverified illustrations, never an opportunity value or established saving. Missing required financial evidence or framework history prevents a native-complete total. A separate standalone subtotal may include technically eligible resources with supported economics and unknown platform history, but must carry that qualification and `framework_context_complete:false`; never label it fully assessed/native-complete. Preserve the resource's standalone eligibility and supplied amounts. Never call either total realized savings.

In `assessment.json` these separately named totals are the top-level `illustration_totals` object; `totals.annual_savings` stays null. A standalone run reports unknown platform history as a qualification beside `RecommendationFinalized: not_evaluated`.
