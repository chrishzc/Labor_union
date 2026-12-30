import type { ComponentPropsWithoutRef } from 'react';

export type FeedbackBannerVariant = 'error' | 'warning' | 'status' | 'success';

type FeedbackBannerProps = Omit<ComponentPropsWithoutRef<'div'>, 'role'> & {
  variant: FeedbackBannerVariant;
  /** Preserve an existing live-region role when its urgency differs from its visual tone. */
  role?: 'alert' | 'status' | null;
};

export function FeedbackBanner({ variant, role, className, children, ...rest }: FeedbackBannerProps) {
  const defaultRole = variant === 'error' || variant === 'warning' ? 'alert' : 'status';
  return <div {...rest} className={['ui-feedback-banner', `ui-feedback-banner--${variant}`, className].filter(Boolean).join(' ')}
    role={role === null ? undefined : role ?? defaultRole}>{children}</div>;
}
