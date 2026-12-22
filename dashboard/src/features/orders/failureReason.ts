export function orderFailureLabel(reason: string): string {
  switch (reason) {
    case 'exchange_insufficient_funds':
      return 'Insufficient available balance'
    case 'exchange_price_limit':
      return 'Order price rejected'
    case 'exchange_expired_request':
      return 'Order request expired'
    case 'prepared_no_transport':
      return 'Order stopped before submission'
    default:
      return reason
  }
}
