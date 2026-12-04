# Roadmap

## Done
- [x] PRD with goals, risks, evaluation plan and success metrics
- [x] Google Sheets ledger: Inventory, Sales, Expenses, Mileage, Tax Summary
- [x] Jan–Nov 2026 sales imported (85 orders), reconciled to e-commerce financial records
- [x] Live business dashboard on top of the ledger
- [x] Transaction report importer with automatic reconciliation
- [x] Reports: true profit per item, return by category, sourcing channels, inventory aging, monthly net profit
- [x] Photo-to-verdict agent: Claude vision identifier, authenticity risk scoring, pricer, coordinator
- [x] MCP server with read tools and propose-only write tools
- [x] Human approval gate and audit log

## Now: marketplace integration (developer access approved)
- [x] Sandbox OAuth flow, tokens stored locally with owner-only permissions (verified in Sandbox)
- [ ] Connect the seller account with read-only scopes first
- [ ] Pricer pulls comps from the Browse API instead of manual input
- [ ] Daily sync of new orders, refunds and shipping labels into the ledger
- [x] Lister: first listing published in Sandbox, only after owner approval
- [x] Approval dashboard: review, edit, approve or reject drafts in the browser
- [ ] Photo upload: built, verifying in Sandbox

## Then: evaluation and launch gate
- [ ] Build an evaluation set from past inventory with known outcomes
- [ ] Run the agent blind and score it
- [ ] Pass the launch gate before going live
- [ ] Measure baselines before launch

## After launch
- [ ] Monthly email report
- [ ] Agent performance panel on the dashboard
- [ ] Ongoing review of misses
