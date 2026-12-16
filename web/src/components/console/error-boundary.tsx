import { Component, type ErrorInfo, type ReactNode } from "react";
import { RefreshCw, TriangleAlert } from "lucide-react";
import { Button } from "@/components/motion/button/base";

interface ErrorBoundaryProps {
  children: ReactNode;
}

interface ErrorBoundaryState {
  error: Error | null;
}

const CHUNK_ERROR = /dynamically imported module|Loading chunk|ChunkLoadError|Failed to fetch|Importing a module script failed/i;

export class ErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = { error: null };

  static getDerivedStateFromError(error: Error): ErrorBoundaryState {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error("界面渲染失败", error, info.componentStack);
  }

  render() {
    const { error } = this.state;
    if (!error) return this.props.children;
    const chunkFailure = CHUNK_ERROR.test(`${error.name} ${error.message}`);
    return (
      <div className="error-boundary" role="alert">
        <div className="error-boundary-card">
          <span className="error-boundary-icon" aria-hidden="true"><TriangleAlert size={20} /></span>
          <div>
            <h2>{chunkFailure ? "页面资源已更新" : "页面显示异常"}</h2>
            <p>{chunkFailure ? "应用发布了新版本，刷新即可继续使用。" : "界面遇到错误，重新加载后通常可以恢复。"}</p>
          </div>
          <Button onClick={() => window.location.reload()}>
            <RefreshCw size={15} />重新加载
          </Button>
        </div>
      </div>
    );
  }
}
