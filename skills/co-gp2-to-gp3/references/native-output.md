# Optional native-shaped outputs

Read this only when the user explicitly asks for a native-shaped projection, a replay packet for the native finder (not part of this package), or native-reader metadata. None of it is needed for `assessment.json` or the customer report, and none of it changes a check, formula or decision. When produced, save these files under `evidence/` and point each finding's optional `source_output` at its projection row: `{"kind": "guided_projection", "evidence_ref": "evidence/native-projection.json#/resources/0"}`. A projection written by an agent is never native finder JSON. Stage numbers refer to `SKILL.md`.

## Native-shaped projection

The native-shaped projection uses source field names for comparable facts (`resourceId`, `annualCost`, `publicAnnualCost`, `annualSavings`, `gp3Iops`, `gp3Throughput`, and validation `name`, `approved`, `type`, `value`), plus `assessment_kind: "guided_transcription"`, the final `cost_basis`, source references, scope/time/configuration, calculation traces, totals and unresolved evidence. `RecommendationFinalized` remains explicitly labelled as the same empty-history adapter assumption.

For each resource retain `savings_calculated`. A pre-calculation rejection may retain source-initialized `annualSavings=0` for comparison, but its customer-facing saving must be null/unknown, not “saves $0”. A real savings-gate rejection retains calculated amounts, including negative values.

For each resource the projection holds:

- Native `decision`: `proceed`, `do_not_proceed`, `needs_evidence`, or `assessment_error`; this is a **skill result**, not a serialized native finder verdict. A missing input/read is `needs_evidence`; a completed failed source check is `do_not_proceed`; a denied/failed read is an error. Use `proceed` only for the applicable resource/savings checks and state the unavailable CloudFix-only checks separately. The common `decision` follows from it through the guide's mapping.
- `approved` for all algorithm-ledger checks, `stopProcessing` for a fail-fast rejection, and each check's native `name`, `approved`, `type`, parsed `value`, evidence and reason; list checks skipped after fail-fast separately. A supplied successful empty instance read produces the source's `Ec2InstanceDescribable=false` rejection; it is not an absent-response request.
- When approved, unchanged size and target `gp3`, `gp3Iops`, `gp3Throughput`, plus the six sizing intermediate values.
- Current annual cost, target annual cost, annual saving and `savingsPercentage`; the separate `publicSavings` amount and `publicSavingsPercentage`; public-cost breakdown, discount-ratio display value, price source/date/fallbacks and all input substitutions. Preserve these explicit calculated fields when a savings gate rejects the result too. When rejected, retain the reasons; do not present hypothetical settings as an approved change.
- `execution_outcome: not_executed` and `observed_saving: null`. An estimate is not an observed saving.

## Run metadata in every saved file

The shared run-metadata object is defined in `scope-and-access.md`.

Copy this object into every saved assessment, auxiliary selected-scope/input snapshot, request/calculation record, verification record and retry output, using `run_metadata` where necessary. In the replay packet those fields also belong in `run_context`, never as extra fields inside strict `evidence`. Preserve raw AWS response bodies unchanged inside their recorded `output`; put metadata beside them. Save strict evidence only inside the packet, or pair any separate `evidence.json` with the complete `context.json` and include both at every handoff. Read back every saved file to verify metadata and evidence survived; do not assume that a complete main report compensates for an incomplete input copy. Human-readable reports must identify the classification and any experiment/overrides and link the complete context.

## Exact replay and pricing-provenance contract

Save `replay-packet.json` with top-level `evidence` and `run_context`. `evidence` uses the strict input contract in `scope-and-access.md`, with every required AWS response and the accepted resource costs. `run_context` uses the **exact field names below**. Do not substitute `pricingLookups` or `selectedResourceIds`: the native reader does not interpret those aliases. This is an output contract; using it does not require downloading or running the native executable.

Structural template for a completed assessment (unquoted identifiers stand for actual recorded/computed values; serialize valid JSON, never literal placeholders):

```js
{
  evidence: completeEvidence,
  run_context: {
    ...sharedRunMetadata,
    mode: "live_collection", // "replay" for recorded input
    status: "complete",
    scope: { account: accountId, region, selected_volume_ids: selectedIds,
             discovery: discoveryMethod }, // "DescribeVolumes gp2 inventory" or "selected_ids"
    reads: completeResourceAndPricingReadRecords,
    pricing_lookups: completePriceLookupRecords,
    cost_basis: "public_price_estimate", // "caller_supplied_costs" for supplied costs
    cost_input: null, // supplied costs: the supplied { currency, source, period, resources } unchanged
    qc: { checkpoint_b: { artifact: declaredFinalReviewPath } }
  }
}
```

`sharedRunMetadata` is the object defined in `scope-and-access.md`. For supplied costs, `cost_input.resources` must equal `evidence.resources`, including exact numeric amounts. `qc.checkpoint_b.artifact` is optional: it is the path of a saved independent review of this packet. Include `qc` only when such a review actually ran and its record is saved at that path; otherwise omit `qc`. Never create the field, a review file or a hash to make a review appear, and do not rewrite a reviewed packet to embed its review. Do not fabricate a native build identifier or monitoring records.

Each `pricing_lookups` entry has `{query, region, unit, raw_price, fallback_used}`. Copy the complete actual GetProducts request into `query`, the priced workload region into `region`, and use the exact unit `GB-Mo`, `IOPS-Mo` or `GiBps-mo`. `raw_price` is the selected USD dimension **before** unit conversion (throughput is the GiBps-month rate before division by 1024), or null for an actual successful lookup with no price. `fallback_used` is true for null/undefined price and also for zero throughput, following `pricing.md`; an access error is not a fallback. Retain selected SKU/dimension, publication/effective dates and matching full raw read alongside these required fields. The four entries must be supported by the corresponding complete responses; never add entries merely to make a native “pricing verified” label appear.

Every resource/Pricing read record contains `{service, operation, region, profile, input, observed_at, output}` with the complete original input/output and real observation time. Failure preserves `{error:{code,message,aws_request:{action,profile,region,input}}}` and original diagnostics instead of a fabricated successful output. The expected EC2 dry-run `DryRunOperation` is an authorized access check, not a failed read: record `access_check:{status:"authorized",response:{code:"DryRunOperation",message}}` with the actual response/diagnostics, without setting `error` or fabricating resource output. Keep all pages and failed attempts. Store resource/Pricing reads in `run_context.reads`. Preserve the raw AWS body unchanged, with run metadata outside it.

For a **`public_prices`** assessment, the default, use `cost_basis:"public_price_estimate"`, `cost_input:null` and the real pricing lookups. Source/period in the native cost summary may legitimately be null for that mode. For **supplied costs**, use `cost_basis:"caller_supplied_costs"` with the supplied `{currency,source,period,resources}` unchanged; do not invent billing provenance. Raw fixtures lacking provenance remain `supplied_evidence` with unknown price verification.

For **completed empty inventory**, use `no_candidates:true`, empty resources/selected IDs and all completed empty GP2 inventory pages; dry-run, denial or absent inventory is insufficient. A `public_prices` empty run retains `cost_basis:"public_price_estimate"`.

At every handoff preserve the complete packet/context, including caller metadata and verification findings. If supplied historical records contain earlier reviews or waivers, retain them as history; they are not prerequisites for a new run and must not be replaced with a fabricated pass. Native replay promotes known fields such as `scope`, `reads`, `pricing_lookups`, `cost_input`, `configuration`, `experiment` and `cost_basis`; other original fields remain under `context.original_input.run_context`. Repeated replay must retain that original-input chain too. Native mode/status/classification are derived rather than trusted labels. A supplied status alone is not a general error-replay guard; retain the actual failed read and incomplete evidence. The native summary references `/pricing_lookups` in its context artifact; retain this path even when also providing a shorter human summary.

## Checking these outputs

When these outputs were requested, the stage 5 self-check also covers them:

- All source checks and their order/control flow, every sizing/cost expression and unrounded total, counts and complete resource coverage, raw evidence and pagination, pricing qualifications, the exact metadata contract above, preserved failures/experiment metadata and consistency between prose and machine fields.
