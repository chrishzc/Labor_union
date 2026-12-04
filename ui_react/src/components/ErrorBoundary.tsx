/**
 * @file ErrorBoundary.tsx
 * @description React 錯誤邊界元件，攔截渲染異常並提供友善復原介面。
 */
import { Component, type ErrorInfo, type ReactNode } from 'react';

interface Props {
  children: ReactNode;
  fallback?: ReactNode;
}

interface State {
  hasError: boolean;
  error: Error | null;
}

export class ErrorBoundary extends Component<Props, State> {
  public state: State = {
    hasError: false,
    error: null,
  };

  public static getDerivedStateFromError(error: Error): State {
    return { hasError: true, error };
  }

  public componentDidCatch(error: Error, errorInfo: ErrorInfo): void {
    console.error('ErrorBoundary 攔截到錯誤:', error, errorInfo);
  }

  private handleReset = (): void => {
    this.setState({ hasError: false, error: null });
  };

  public render(): ReactNode {
    if (this.state.hasError) {
      if (this.props.fallback) {
        return this.props.fallback;
      }

      const { error } = this.state;
      const isChunkLoadError = error?.name === 'ChunkLoadError'
        || /(?:failed to fetch|error loading) dynamically imported module|importing a module script failed|loading chunk|unable to preload css for/i.test(error?.message ?? '');

      return (
        <div style={{
          display: 'flex',
          flexDirection: 'column',
          alignItems: 'center',
          justifyContent: 'center',
          minHeight: '320px',
          padding: '32px',
          margin: '24px',
          borderRadius: '16px',
          backgroundColor: '#fff8f6',
          border: '1px solid #fed7aa',
          textAlign: 'center',
          boxShadow: '0 4px 12px rgba(0, 0, 0, 0.05)',
        }}>
          <div style={{ fontSize: '48px', marginBottom: '16px' }}>⚠️</div>
          <h2 style={{ fontSize: '1.25rem', color: '#9a3412', marginBottom: '8px', fontWeight: 700 }}>
            畫面載入發生異常
          </h2>
          <p style={{ fontSize: '0.9rem', color: '#7c2d12', maxWidth: '480px', marginBottom: '16px', lineHeight: 1.5 }}>
            {isChunkLoadError
              ? '頁面載入失敗，可能是系統剛完成更新。請點擊「重新載入頁面」取得最新畫面。'
              : '系統在此區域遇到意外錯誤。您可以點擊下方按鈕重試，或重新整理頁面。'}
          </p>
          <div style={{ display: 'flex', gap: '12px' }}>
            <button
              onClick={this.handleReset}
              style={{
                padding: '8px 18px',
                borderRadius: '8px',
                border: 'none',
                backgroundColor: '#ea580c',
                color: '#fff',
                fontWeight: 600,
                fontSize: '0.9rem',
                cursor: 'pointer',
              }}
            >
              重新嘗試
            </button>
            <button
              onClick={() => window.location.reload()}
              style={{
                padding: '8px 18px',
                borderRadius: '8px',
                border: '1px solid #d1d5db',
                backgroundColor: '#fff',
                color: '#374151',
                fontWeight: 600,
                fontSize: '0.9rem',
                cursor: 'pointer',
              }}
            >
              重新載入頁面
            </button>
          </div>
        </div>
      );
    }

    return this.props.children;
  }
}

export default ErrorBoundary;
