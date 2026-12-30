import type { ComponentPropsWithoutRef, ReactNode } from 'react';

type CollapsibleSectionProps = ComponentPropsWithoutRef<'details'> & {
  summary: ReactNode;
};

export function CollapsibleSection({ summary, children, className, ...rest }: CollapsibleSectionProps) {
  return <details {...rest} className={['ui-collapsible-section', className].filter(Boolean).join(' ')}>
    <summary>{summary}</summary>
    {children}
  </details>;
}
