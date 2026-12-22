# `public_prices` mode: subscription pricing evidence and quotation

Read this at stages 2 and 4 of `guided.md` in `public_prices` mode, the default (`scope.pricing_mode:"public_prices"`). `savings.md` holds the savings formula and the limits of this per-user model.

If the pricing page cannot be fetched, or it does not establish the rate for the confirmed edition, plan and role, the quotation is unknown: the row is `error` for a failed fetch and `needs_evidence` otherwise, `costs` is `not_calculated`, and the issue names the page. The reference rates below are a check against the fetched page, never a substitute for it.

In **`public_prices`** mode, establish role, edition, currency, applicable region/offer and independently billable subscription quantity, and the monthly/annual plan or term where it can be read. ListUsers alone establishes none of the pricing/entitlement facts. DescribeAccountSubscription or supplied account records can establish edition/authentication, but not every term, commitment or cross-account license. Fetch the [official pricing page](https://aws.amazon.com/quicksight/pricing/), retain the relevant complete pricing evidence, URL and retrieval date, and verify applicability. Reference USD monthly unit rates checked 2026-11-17 are:

| Confirmed edition/plan and allowed role | Monthly unit rate | Twelve-month subscription-cost illustration |
|---|---:|---:|
| Enterprise AUTHOR or ADMIN | 24 | 288 |
| Enterprise AUTHOR_PRO or ADMIN_PRO | 40 | 480 |
| Enterprise READER_PRO | 20 | 240 |
| Standard AUTHOR or ADMIN, annual plan | 9 | 108 |
| Standard AUTHOR or ADMIN, monthly plan | 12 | 144 |

Recheck these rates for the actual assessment; they are not perpetual constants. Execute `quotedAnnualSubscriptionCost = monthlyUnitRate * establishedBillableQuantity * 12`, retaining the unrounded inputs/expression. This forward illustration is twelve monthly rates; do not divide it by 30. When the edition and role establish one independently billed subscription for a user and one rate, the quotation supplies the **previously absent** `resource.annualCost`, with `costs.basis:"public_price"` and labeled provenance. On the Enterprise edition an unread plan does not block the quotation: use the monthly plan's rate and say in `costs.qualifications` that an annual commitment is listed lower, so the billed saving may be lower. A Standard plan that is not established leaves two rates and no quotation. Preserve original input separately and never overwrite a supplied annualCost. Run the unchanged native assignment/guards on this constructed input; call its saving an estimate at AWS list price, not a billed or marginal account saving.

## The script's `public_prices` mode

`scripts/assess.py` (`--pricing-mode public_prices`, the default) makes the same quotation from two reads instead of the pricing page:

- `quicksight:DescribeAccountSubscription` gives the edition. Only `ENTERPRISE` is quoted. For `STANDARD` the plan (monthly or annual) sets the rate and is not readable, and `ENTERPRISE_AND_Q` has its own products; those rows are `needs_evidence`, and their issue states the edition read; no cost is asked for. An answer without an edition is a failed read.
- `pricing:GetProducts` (`AmazonQuickSight`, in `us-east-1`) gives the monthly rate per subscription kind: the global monthly Enterprise user product for AUTHOR and ADMIN (the script's `PUBLIC_QUERIES` holds the exact filters), and the paid `Author Pro Subscription` or `Reader Pro Subscription` product of the assessed region for the Pro roles. The script reads every page. Exactly one product in the answer, with one positive per-user on-demand price, establishes the rate; anything else, a second product of any unit or term included, is `needs_evidence`. A PriceList of another shape is a failed lookup.

The quote is `monthlyUnitRate * 1 * 12`, the monthly Enterprise plan, with basis `public_price`. A user that passed every other check gets it as its annual cost: checks 7 and 8 run on it, a `recommended` row carries it in `costs` and it is totaled. The script does not read the account's plan, and an annual Enterprise commitment is listed lower, so the row's `costs.qualifications` and a run-level qualification say that the billed saving may be lower. A user a check rejected, or with a check that could not be evaluated (for example a failed or missing activity, tag or asset read, an identity whose sign-ins the lookup is not shown to see, an opt-out value that is not a string), is not priced, and its kind is not looked up. A denied or failed read is one run-level issue and `error` rows, never a zero cost. The reads are saved in `evidence/public-prices.json`.
