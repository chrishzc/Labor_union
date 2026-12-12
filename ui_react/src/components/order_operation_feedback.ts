import { OrderMutationError, formatOrderMutationError } from '../api/orders/order_mutation_errors';
import { ApiHttpError } from '../api/shared/typed_errors';

export function orderOperationFeedback(error: unknown, fallback: string): string {
  const rawMessage = error instanceof Error ? error.message.trim() : '';
  const code = error instanceof ApiHttpError || error instanceof OrderMutationError ? error.code : '';
  const messageIsOnlyCode = rawMessage === code || /^[a-z][a-z0-9]*(?:[_-][a-z0-9]+)+$/i.test(rawMessage);
  return formatOrderMutationError(error, messageIsOnlyCode ? { friendlyMessage: fallback } : undefined)
    ?? (messageIsOnlyCode ? fallback : rawMessage || fallback);
}
