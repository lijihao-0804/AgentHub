import type { ReactNode } from "react";
import BrandMark from "@/components/ui/brand-mark";

export default function AuthLayout({
  title,
  children,
  alternate,
}: {
  title: string;
  children: ReactNode;
  alternate: ReactNode;
}) {
  return (
    <section className="auth-card glass-auth" aria-labelledby="auth-form-title">
      <div className="glass-auth-brand-pane">
        <div className="auth-brand" translate="no"><BrandMark size={26} />AgentHub</div>
        <div className="glass-auth-lens" aria-hidden="true"><BrandMark size={80} /></div>
      </div>
      <div className="glass-auth-body">
        <h1 id="auth-form-title">{title}</h1>
        {children}
        <p className="auth-alt">{alternate}</p>
      </div>
    </section>
  );
}
