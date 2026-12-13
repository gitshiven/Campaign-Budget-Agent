# Example requests and answers

## Worked sample (official expected answer)

### case_01

- case_id: case_01
- campaign_id: campaign_03
- question: Boston's cheaper Starbucks video is on the booking list and Seattle has a video and a text ad under review. Divide the $180 using the completed Boston comparison and the Seattle reports visible at cutoff. Explain why the pending Seattle text result cannot change today's booking, then propose a single opening-shot test with a timestamp. Count one first paid app order per new customer after an ad-attributed install, once a participating store fulfills it.
- as_of: 2026-06-05
- decision_deadline: 2026-06-07
- budget_usd: 180.0
- objective: cost_per_outcome
- success_event: first_fulfilled_attributed_app_order
- outcome_value_usd: 
- incentive_cost_usd: 
- secondary_metric: seven_day_uninstall_rate
- secondary_operator: <=
- secondary_limit_pct: 10.0

Expected answer (sample_output.csv):

- **case_id**: case_01
- **allocations_json**: [{"ad_variant_id":"ad_12","scope":{"scope_id":"scope_110"},"allocation_usd":55},{"ad_variant_id":"ad_13","scope":{"scope_id":"scope_29"},"allocation_usd":110}]
- **unallocated_budget_usd**: 15
- **decision_metrics_json**: [{"ad_variant_id":"ad_13","scope":{"scope_id":"scope_110"},"primary":{"name":"cost_per_outcome","value":6.0,"unit":"USD","status":"confirmed"},"secondary":{"name":"seven_day_uninstall_rate","value":12.0,"unit":"percent","status":"confirmed","operator":"<=","limit":10,"meets_limit":false}},{"ad_variant_id":"ad_12","scope":{"scope_id":"scope_110"},"primary":{"name":"cost_per_outcome","value":9.0,"unit":"USD","status":"confirmed"},"secondary":{"name":"seven_day_uninstall_rate","value":4.0,"unit":"percent","status":"confirmed","operator":"<=","limit":10,"meets_limit":true}},{"ad_variant_id":"ad_13","scope":{"scope_id":"scope_29"},"primary":{"name":"cost_per_outcome","value":6.0,"unit":"USD","status":"confirmed"},"secondary":{"name":"seven_day_uninstall_rate","value":3.33,"unit":"percent","status":"confirmed","operator":"<=","limit":10,"meets_limit":true}},{"ad_variant_id":"ad_12","scope":{"scope_id":"scope_29"},"primary":{"name":"cost_per_outcome","value":10.0,"unit":"USD","status":"confirmed"},"secondary":{"name":"seven_day_uninstall_rate","value":null,"unit":"percent","status":"pending","operator":"<=","limit":10,"meets_limit":null}}]
- **creative_recommendations_json**: [{"ad_variant_id":"ad_13","element":"video opening","reference":"00:03–00:04","proposed_change":"Open with the phone shot and the on-screen line “Order ahead in the app.”","reason":"The phone shot gives viewers a clear next step. Test it up front and measure completed orders.","source_id":"video-segment_02"}]
- **comparisons_json**: [{"status":"analyzed","comparison_id":"ab-test_01","arms":["arm_01","arm_02"],"varied":["video attached versus text only"],"held_fixed":["copy","CTA","offer","audience","placement","spend"],"finding":"Video was cheaper at $6 per fulfilled order, but 12% uninstalls missed the 10% limit. Text passed at 4% and cost $9 per order."},{"status":"proposed","comparison_id":null,"arms":["current opening","order ahead shown first"],"varied":["opening scene"],"held_fixed":["Seattle audience","copy","CTA","offer","placement"],"decision_rule":"Switch if the edit lowers cost per fulfilled first order and seven-day uninstalls stay at or below 10% after both arms settle."}]
- **evidence_refs_json**: [{"source_id":"case_01","detail":"$180 remaining and 10% maximum uninstall rate"},{"source_id":"ab-test_01","detail":"Boston video versus text comparison"},{"source_id":"outcome-report_02","detail":"Video produced 12 qualifying Boston orders"},{"source_id":"secondary-report_01","detail":"Boston video had 3 uninstalls from 25 reviewed installs"},{"source_id":"outcome-report_04","detail":"Text produced 8 qualifying Boston orders"},{"source_id":"secondary-report_02","detail":"Boston text had 1 uninstall from 25 reviewed installs"},{"source_id":"ad-limit_01","detail":"Boston text is capped at $55"},{"source_id":"outcome-report_06","detail":"Video produced 15 qualifying Seattle orders"},{"source_id":"secondary-report_03","detail":"Seattle video had 1 uninstall from 30 reviewed installs"},{"source_id":"secondary-report_04","detail":"Seattle text uninstall count was pending"},{"source_id":"scope_29","detail":"Seattle allocation limit is $110"},{"source_id":"video-segment_02","detail":"Phone shot and “Order ahead in the app” at 00:03–00:04"},{"source_id":"delivery_04","detail":"ad_12 ran in Seattle on May 31. $90 spent, 7,430 impressions, 151 clicks."}]
- **rationale**: Use Boston text. The video is cheaper per order but misses the uninstall limit. In Seattle, the text ad’s uninstall report arrives Jun 8, a day late for this decision. Keep the Seattle video and try the order-ahead phone shot as its opener.

## Agent answers from the submitted output.csv

### case_639

Question: The Panchvati, Nashik Amul parlour needs a rollout decision. Both arms use the same storefront image. Check the address visible in the asset and the account’s production rule before authorizing spend. A rollout ad can use confirmed Panchvati copy with a creative that shows the correct location or displays no other store address. The storefront image must run in full because production is locked until after the deadline. No alternate artwork, crop, or text-only version is approved for this flight. What can go live, and what did the historical test isolate? Count one eligible paid parlour purchase per campaign code, verified by the store receipt.

Budget $150, objective cost_per_outcome, success event verified_eligible_in_store_purchase, limit invalid_campaign_code_rate <= 10%, as_of 2026-05-22

- **allocations_json**: []
- **unallocated_budget_usd**: 150
- **rationale**: Nothing goes live; the full $150 stays unallocated by choice. The locked storefront image shows a Waluj, Sambhajinagar address, not Panchvati. Production rules allow only a correct-location or no-address creative, and no alternate artwork is approved. Marathi copy performs better ($4.28 vs $7.23, 8.41% invalid codes) but can't run with this image.
- **creative_recommendations_json**: [{"ad_variant_id":"ad_188","element":"Footer address text","proposed_change":"After the deadline, swap the footer for the Panchvati, Nashik parlour address or remove it. Keep the Marathi copy and the Learn more CTA. Scene: same storefront photo, headline 'Your favourite flavours, now closer to you.'","reason":"The image shows a Sambhajinagar address, which conflicts with the Panchvati copy.","reference":"PLOT NO.-29, GUTTA NO-170, MAHAVEER NAGAR CIDCO WALUJ MAHANAGAR, SAMBHAJINAGAR-431136"}]

### case_54

Question: Samsung can take one California Fold8 switcher booking before the return-window review. Which signed booking supports more retained orders after you check the returns ceiling? Count one paid and fulfilled Fold8 switcher order per eligible household if kept through the return window. Book at most one complete block at its signed amount. No partial blocks. For each block, divide its quoted budget by the historical spend on that ad and multiply by the qualifying outcomes from that same delivery. Round the projected count down to a whole outcome. Use the settled historical secondary rate to check eligibility.

Budget $160, objective max_confirmed_outcomes, success event retained_eligible_fold8_switcher_order, limit eligible_fold8_return_rate <= 10%, as_of 2026-03-26

- **allocations_json**: [{"ad_variant_id":"ad_41","scope":{"scope_id":"scope_336"},"allocation_usd":150}]
- **unallocated_budget_usd**: 10
- **rationale**: Book the $150 group-chat ad in California. Projected 11 retained orders (150/1453.08×108) versus 7 for the $71 Quick Share block (71/1453.08×156). Its return rate is 7.63% (90/1180), within the 10% limit. Only one complete block is allowed, so $10 stays unallocated. The critic's raw-outcome ranking ignores block price.
- **creative_recommendations_json**: []

### case_82

Question: The client has $125 left. How many dollars can go into next week’s budget to support first submitted reviews of passing agent changes, and how would you test the second variant later? The shared cap covers ad_135 and ad_136 together. The shared cap published and effective on 2026-09-29 was $133. The shared cap published and effective on 2026-10-05 is $110. The draft creative question is ‘should the ad show a passing test result before the demo preview?’ The test is awaiting approval. Give the current rollout allocation and recommend a comparison if it addresses the question. Credit one review per eligible developer once the assigned change passes the tests and they submit the review.

Budget $125, objective cost_per_outcome, success event first_submitted_review_of_passing_agent_change, limit first_exercise_test_failure_rate <= 12%, as_of 2026-10-06

- **allocations_json**: [{"ad_variant_id":"ad_135","scope":{"scope_id":"scope_1381"},"allocation_usd":72},{"ad_variant_id":"ad_136","scope":{"scope_id":"scope_1382"},"allocation_usd":38}]
- **unallocated_budget_usd**: 15
- **rationale**: $110 can go into next week's budget, because the current shared cap is $110, not $133. The other $15 stays unallocated: more would break that cap. The Northeast ad (ad_135) gets its $72 limit: $5.09 per review, 9.09% failure. The West Coast ad (ad_136) gets $38: $8.15 per review, 10.47% failure. Both pass the 12% limit. The test waits for approval.
- **creative_recommendations_json**: [{"ad_variant_id":"ad_136","element":"Opening before demo preview","proposed_change":"Variant B: open with a passing-test result card (green 'all exercise tests passed' on the starter repo), then the demo preview. Headline: 'Your agent's change passed. Now review it.' CTA: Sign Up. Control is the current ad with the demo first.","reason":"The draft question is whether to show a passing result before the demo. No past comparison isolates this.","reference":"ad_136 copy: 'Check that the assigned change passes the exercise tests'","source_id":"ad_136"}]

### case_323

Question: IKEA has $120 left for eligible New York City anchoring kit requests. The delivery dashboard has a newer result than the eligibility team’s signed seven-day reconciliation. The account counts one eligible request per household within seven days. For each delivery, the latest signed seven-day reconciliation available at the cutoff replaces earlier signed snapshots. A dashboard export marked operational can help explain demand. Which creative should get the money, and which reported counts support the plan? Count each eligible wall-anchoring kit request once, after fulfillment confirms it.

Budget $120, objective cost_per_outcome, success event confirmed_eligible_kit_request, limit kit_eligibility_rejection_rate <= 12%, as_of 2026-01-29

- **allocations_json**: [{"ad_variant_id":"ad_05","scope":{"scope_id":"scope_490"},"allocation_usd":120}]
- **unallocated_budget_usd**: 0
- **rationale**: Fund the safety-message creative (ad_05) in New York City with the full $120. Its signed seven-day count is 17 requests, or $6.58 each. The dresser-owner creative's latest signed count is 13 ($8.60 each), which replaces the earlier 23. The dashboard's 27 is an operational 14-day export with repeat households. Both ads pass the 12% rejection limit.
- **creative_recommendations_json**: []
