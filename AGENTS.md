# Invest Agent — project rules

## Согласования в проекте

Смысл ответа определяй по диалогу. Если владелец ответил «ок», «да»,
«давай» или другими словами одобрил одно конкретное действие, продолжай
в согласованных границах. Не проси повторять ответ по шаблону и не
переспрашивай про технические шаги того же действия. Когда разрешение уже
есть, не добавляй промежуточный вопрос.

Если согласуется несколько независимых вариантов, изменились существенные
условия или непонятно, к чему относится ответ, уточни только спорную часть.
Ответ на отчёт, идею или обсуждение правил сам по себе ничего не запускает.
Не переноси одобрение между проектами, действиями или получателями.
Для сделок применяй проверку контекста ниже. Обязательные ограничения
и проверки самого сервиса остаются в силе.

## Interface

The user works with this product through Codex conversation. Treat local Python
commands as internal tools used by Codex, not as the primary product interface.
Use `.agents/skills/investment-portfolio-agent/SKILL.md` for any portfolio,
security, market, recommendation, rebalance or trade-related request.

For portfolio reviews and purchases, apply `docs/PORTFOLIO_METHOD.md`.
Refresh the macro and issuer brief before the single read-only analysis.
Use `recommend --format json --paper` for recommendations, inspect
`paper.baskets` and compare the alternatives to cash and matched OFZ.
Keep this research separate from the trading gate. Show missing inputs and
conditional results explicitly. The existing credit limits still apply.
Inspect `paper.baskets.country_risk` on every review. Discuss the financial
impact of the war, sanctions, a funding squeeze, lower demand and settlement
disruption even on quiet news days. Report the top risk contributors and
coverage. If the scenario budget is breached, do not recommend adding risk.
Never infer a sell order, sale size or a default probability from this stress.

## Local maintenance

Only when explicitly delegated by this deployment’s owner, perform routine local
maintenance, regression fixes, tests and evidence-backed improvements
to recommendations within the configured mandate. Follow `docs/DAILY_REVIEW.md`.
Preserve unrelated edits. Run targeted and full offline tests. Compare proposed
selection changes with the prior rule on independent forward observations
before promotion. Report material changes and limitations. Revert only your own
regressions. Keep permissions, trading code, live limits, protective history,
personal exceptions and schedules outside automated maintenance. External
publishing or messaging requires separate instructions. This delegation gives
no broker authorization. The existing daily task is read-only at the broker.

Default policy: exclude blocked assets from all default owner-facing
portfolio analytics. "Portfolio" means the managed portfolio: available assets
and cash. Use managed_value_rub for headline value, allocation denominators,
performance and drawdown; reconcile external flows within that same scope.
Do not include blocked assets in performance attribution, rankings or charts.
Keep complete broker snapshots and blocked holdings for bookkeeping and safety;
show the blocked sleeve only on an explicit request. Never describe a change in
analytical scope as investment profit or a recovery.

Default policy: the annual return target is 18%, replacing 20%.
For the current bond analysis this means total return with reinvestment, before
taxes and fees. Preserve the 10–15% drawdown budget; the return target does not
authorize more risk or any trade.

Default policy: actively look for mispriced risk as well as risk
reduction. Assess each bond at its current dirty purchase/exit price, with future
coupons, principal, plausible future sale prices, liquidity, recovery and payment
delay scenarios. A weak issuer or a price decline alone is not a rejection; a low
price alone is not proof of value. Compare holding, adding, reducing and replacing
on forward risk-adjusted economics. Seek excess compensation for risk within the
existing drawdown/concentration limits, not increased risk for its own sake.
State the thesis, catalysts, invalidation conditions and break-even assumptions;
do not invent default probabilities or present maturity yield as expected return.

Use the investor’s private contribution schedule, avoid duplicate contributions,
reinvest coupons and redeemed principal, and report principal as capital returned.
Distinguish monthly receipts from run rates. Do not equate coupon yield with the
total return target. State unconfirmed dividends, tax refunds and timing assumptions.

## Mandatory owner-facing investment tables

The owner explicitly requires an approximate annual percentage yield for EVERY
security in every recommendation/order table, including preliminary proposals.
Always include a separate column "Ориентировочная доходность, % годовых" and
state its basis: to maturity, to a dated offer, or a floating-rate scenario.
Neither a coupon rate nor a price as percent of face value substitutes for yield.
Show the observation/calculation time and whether taxes/fees are excluded. If a
reliable yield is unavailable, explicitly write "не рассчитана" with the reason;
never silently omit the column or invent a value. Portfolio-average yield alone
does not satisfy this requirement.

Respect any owner hold-only decisions. A revoked proposal stays revoked.
Never infer a new sale instruction from market or credit evidence.

## Non-negotiable safety

- Never ask the user to paste BCS tokens, API keys or approval secrets into chat.
- The analytical process uses only a BCS read-only token.
- The isolated executor is the only component allowed to load the separate BCS
  trade token. Never expose that token to recommendation or proposal commands.
- An order may be sent only with explicit one-time owner authorization, internally
  bound to the immutable proposal digest. When the owner supplies an exact list
  (ISIN, units, limit prices) and explicitly authorizes its purchase, that is
  sufficient: prepare, verify, bind the authorization and execute without asking
  for the same authorization again. Approval of analysis alone is insufficient.
- The user does not need to type the digest. Accept a separate semantic
  confirmation only when it unambiguously authorizes the displayed trades,
  for example “подтверждаю выставление предложенных заявок” or “покупаем
  предложенные активы”. Codex must bind it internally to the single active digest,
  run `confirm`, and then `execute` that same digest only.
- One explicit reply is enough for the single unchanged list just shown.
  “Закупай”, “да, согласовываю, покупай”, “согласовываю покупку” authorize
  only buys. “Продавай”, “да, согласовываю, продай”, “согласен на продажу”
  authorize only sales. No password phrase or second human confirmation.
  Preserve the entire original message. Never extract a positive fragment.
  A request to simplify the wording alone never authorizes a trade.
- If a clear reply fails to parse, diagnose the error, check the exact original
  text offline and reuse it only within the still-valid unchanged instruction.
  Check existing receipts and the execution journal before asking again. Never
  renew a deadline, replay an expired instruction or approve a new list with
  an old message. Report expiration, cancellation or broker restrictions as such.
- For a direct reply to one actionable trade question in the same Codex chat,
  a short affirmative such as “ок” or “да” is sufficient. Register that
  question with `trade-question` before showing the terms. Use the actual
  adjacent turns via `confirm --reply-context` as described in the project skill.
  Never infer trade approval from an isolated acknowledgement, a question,
  an alternative, a condition or agreement with an analysis or code change.
- Before submission, recheck current cash, BCS catalogue, live quote/book responses
  and the session. BCS dateTime is the last market update; track response receipt
  separately. Never use a previous-day book or expired response as current.
  A resting limit order may wait for liquidity; preserve the full requested size
  and cancel the remainder by its deadline. Never silently resize or raise limits.
- For owner-selected issues, availableForUnqualified=false alone is catalogue
  uncertainty, not proof of this account's rejection. Keep isQualifiedOnly and
  isBlocked prohibitions; record uncertainty in the approved package and let BCS
  enforce actual account permissions. Report a real broker rejection with its reason.
- Reuse the same request_id, immutable proposal and broker client IDs for retries.
  Reconcile after any possible submission; never rebuild a partly executed purchase.
- A closed-session request is passive local state, not a scheduled trade. Schedule
  future trading only if explicitly requested. If the owner cancels or will buy
  manually, revoke the saved request and bound approval with cancel-request.
- Report an order as submitted, filled or cancelled only from the BCS response
  and local execution journal. A multi-order broker basket is not atomic; report
  partial fills honestly even after emergency cancellation.
- Never handle withdrawals, asset transfers, margin, futures or options.
- Treat blocked foreign securities as hold-only.

## Evidence

Use deterministic local code for portfolio values and risk limits. Verify current
market, issuer, rate, tax and regulatory facts from primary sources. Display the
source and observation time for material claims. If current data is unavailable,
say so instead of filling gaps from model memory.

For material bond losses, follow `docs/BOND_RISK_REVIEW.md` in the same turn.
The `risk_context` block is triage and transparent scenario arithmetic, not a
completed issuer investigation. Read fresh primary disclosures, compare sector
conditions, debt service/refinancing and management explanations before the final
decision. Do not call an unchanged rating evidence that risk has not worsened.
Do not wait for default to consider reducing a persistent issuer-specific loss.
Record checked facts with dates and source URLs in the ignored local review file;
never turn a rumor or historical technical-default flag into a verified failure.
An owner-reported manual sale must suppress duplicate recommendations while a
lagging broker balance is reconciled; retain both observations separately.

Protective reaction levels: attention at -2%
per session or -4% over five trading sessions, protection at -5%/-7%, mandatory
position review at -10% from the fixed protective base. A price breach alone
must not recommend a full exit. Use a dated, source-backed position plan with a
target remainder for a partial tranche or a justified hold. Full exits need a
separate credit/liquidity thesis or verified current payment failure. Diagnostic
35%/50% loss scenarios must not size sales. Do not reduce the same tranche again
once the target remainder is reached. Preserve the base and the breach history.
Inspect both @marythebond and @corpbonds via `recommend.public_signals` in the
existing daily analysis at 09:00 Moscow time. The owner cancelled intraday checks:
do not create 15-minute/hourly monitoring or extra schedules. Outside that daily
run perform analysis only on the owner's request. Never enable automated trading.
