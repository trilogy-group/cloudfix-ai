# Savings: the annual-cost input, formula and guards

Read this at stage 4 of `guided.md` whenever a cost was supplied or quoted from public prices.

## The annual-cost input

The validator consumes `resource.annualCost` and assigns that amount as its savings model. It does not price roles or infer billing from user count. Preserve supplied per-user annualCost, currency, source, observation time and method unchanged. The script takes USD only and one entry per user: it refuses a file with another `currency` or a repeated `resourceId` as unusable input. `--costs` takes one JSON object, `{"currency": "USD", "resources": [{"resourceId": <user arn>, "annualCost": <number from 0 to 1e12>}]}`, with an optional `source` that the run's qualification names; an absent `currency` is read as USD, and a bare list of rows is refused. A synthetic constant has a synthetic basis, not an invented source period. Missing requested cost leaves the financial assessment `needs_evidence` and savings/financial guards unknown; retain all technical evidence. Never silently change a requested price basis, allocate account-level charges equally, or substitute public prices.

## Formula and guards

Execute for **every result**, including rejected ones, when cost is supplied:

```text
annualSavings = resource.annualCost
projectedAnnualCost = resource.annualCost - annualSavings
```

The first is the native assignment; the second is a clearly labeled presentation calculation. Do not change this formula with a different role price, retained-asset charge, discount ratio or amortization model. The public-price quotation (`public-pricing.md`) constructs a separately labeled estimate input once the edition, role and rate are established; it never changes the assignment or trusted supplied input. There is no native clamping. Unknown cost remains unknown, not initialized zero displayed as savings. Run source savings guards on not-stopped items; base commonPostValidation clears stopProcessing for approved items first. Minimum equality fails; default zero saving fails. Nonfinite values retain data-quality failure, and native reason `annual-savings-not-finite` (or `annual-cost-not-finite` in maximum when relevant); these reason fields **do not add a native finite-number guard** to the comparisons. Never display nonfinite savings as valid estimates.

Native rejected cleanup removes fixerParameters but retains this finder's incidental annualSavings, finderReportData, tags and fixed-configuration fields already populated. Preserve that control flow. A savings rejection after asset reads therefore differs from an early role/activity rejection. Do not count either as recommended savings. A wrapper-caught per-item exception emits `Exception` / Other with context, error, errorName and stack, then fail-fast; a top-level probe/activity error can instead abort the batch or trigger the framework's permission-denial path. Keep the original fault; do not create normal successful rows or hide it behind native initialized values.

## Limits of the per-user subscription model

- An unknown plan or entitlement is never zero. On the Enterprise edition an unread plan is priced at the monthly plan, with the qualification that an annual commitment is listed lower, so the billed saving may be lower. A Standard plan that is not established leaves two rates and no quotation, and an unknown entitlement leaves the cost unknown.
- IAM Identity Center Pro licenses can be consolidated across the accounts of one organization; a local registration is not automatically a billable subscription. Do not sum ambiguous per-registration Pro quotes or assume deleting one registration removes the license.
- Ordinary READER remains excluded by the finder; session/capacity charges cannot be allocated from inactivity or user count.
- Exclude the account infrastructure fee, SPICE and other product charges from this per-user model. Official account-fee conditions have conflicting wording; neither split the fee among users nor claim deleting a last Pro user removes it. Retained SPICE can also cost more after entitlement loss.
- Annual commitments, removal timing/proration, consolidated licensing and remaining charges leave **verified marginal/account savings unknown** unless applicable independent evidence resolves them.
- Keep each qualification in the saved result.
