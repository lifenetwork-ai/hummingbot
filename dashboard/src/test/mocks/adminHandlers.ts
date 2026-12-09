import { http, HttpResponse } from 'msw'
import { emptyOrders, pendingCommand, recordedOrders, staleBalances } from './adminFixtures'
import { credentialReceipt, drawdownRearmCheckReceipt, drawdownRearmConfirmReceipt, drawdownRearmOverview, reconciliationReceipt, recoveryCheckReceipt } from './receiptFixtures'

// Opt in with server.use(...adminHandlers); never installed in the running app.
export const ADMIN_MOCK_URL = 'https://admin.example.test/api/v1/admin'
export const adminHandlers = [
  http.get(`${ADMIN_MOCK_URL}/orders`, ({ request }) => HttpResponse.json(
    new URL(request.url).searchParams.get('cursor') ? emptyOrders : recordedOrders,
  )),
  http.get(`${ADMIN_MOCK_URL}/balances`, () => HttpResponse.json(staleBalances)),
  http.get(`${ADMIN_MOCK_URL}/commands/:id`, () => HttpResponse.json(pendingCommand)),
  http.get(`${ADMIN_MOCK_URL}/credentials/operations/:id`, ({ params }) => HttpResponse.json({ ...credentialReceipt, id: String(params.id) })),
  http.get(`${ADMIN_MOCK_URL}/reconciliation/:id`, ({ params }) => HttpResponse.json({ ...reconciliationReceipt, id: String(params.id) })),
  http.get(`${ADMIN_MOCK_URL}/recovery/operations/:id`, ({ params }) => HttpResponse.json({ ...recoveryCheckReceipt, id: String(params.id) })),
  // Drawdown re-arm (OKX Demo): check returns a reviewable receipt, rearm leaves the bot stopped.
  http.get(`${ADMIN_MOCK_URL}/risk/drawdown`, () => HttpResponse.json(drawdownRearmOverview)),
  http.post(`${ADMIN_MOCK_URL}/risk/drawdown/check`, () => HttpResponse.json(drawdownRearmCheckReceipt, { status: 202 })),
  http.post(`${ADMIN_MOCK_URL}/risk/drawdown/rearm`, () => HttpResponse.json(drawdownRearmConfirmReceipt, { status: 202 })),
]
