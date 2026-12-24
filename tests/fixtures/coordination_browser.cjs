const fs = require('node:fs');

module.exports = async function run(page) {
  const base = process.env.COGCORE_TEST_API_URL;
  const ownerSid = process.env.OWNER_SID;
  const dotSid = process.env.DOT_SID;
  const dotId = process.env.DOT_ID;
  if (!base || !ownerSid || !dotSid || !dotId) throw new Error('Missing browser fixture environment');
  const origin = base.replace(/\/$/, '');
  const body = {
    idempotency_key: crypto.randomUUID(),
    session_id: 'owner-browser',
    project: 'api-test',
    title: 'DOT-BROWSER-ONE-UUID',
    description: 'Synthetic browser executor acceptance',
    acceptance: 'One claim, one result and independent review',
    next_step: 'Claim and submit',
    assigned_agent_id: `user:${dotId}`
  };
  const createdResponse = await fetch(`${origin}/coord/tasks`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Origin: origin, Cookie: `cogcore_session=${ownerSid}` },
    body: JSON.stringify(body)
  });
  if (createdResponse.status !== 201) throw new Error(`Create failed: ${createdResponse.status}`);
  const task = await createdResponse.json();
  await page.context().addCookies([{ name: 'cogcore_session', value: dotSid, url: origin }]);
  await page.goto(`${origin}/coordination`, { waitUntil: 'networkidle' });
  await page.locator('.task-card').filter({ hasText: 'DOT-BROWSER-ONE-UUID' }).click();
  await page.locator('#openClaim').click();
  await page.waitForFunction(() => document.querySelector('#detailStatus')?.textContent === 'В работе');
  await page.locator('#openSubmit').click();
  await page.locator('#submitComment').fill('DOT-BROWSER-RESULT');
  await page.locator('#submitUrl').fill(`${origin}/coordination`);
  await page.locator('#submitEvidenceDescription').fill(`Browser receipt ${task.task_id}`);
  await page.locator('#submitResult').click();
  await page.waitForFunction(() => document.querySelector('#detailStatus')?.textContent === 'На проверке');
  const receiptResponse = await fetch(`${origin}/coord/tasks/${task.task_id}`, { headers: { Cookie: `cogcore_session=${dotSid}` } });
  const receipt = await receiptResponse.json();
  return { task_id: task.task_id, attempt_id: receipt.attempt_id, status: receipt.status, result: receipt.result, worker: receipt.worker };
};
