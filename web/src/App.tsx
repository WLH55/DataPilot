import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Layout } from "@/components/Layout";
import { DomainsPage } from "@/pages/DomainsPage";
import { JoinsPage } from "@/pages/JoinsPage";
import { MetricsPage } from "@/pages/MetricsPage";
import { PublishPage } from "@/pages/PublishPage";
import { RulesPage } from "@/pages/RulesPage";
import { TablesPage } from "@/pages/TablesPage";
import { WorkbenchPage } from "@/pages/WorkbenchPage";

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 15_000,
      refetchOnWindowFocus: false,
    },
  },
});

export function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <Routes>
          <Route path="/" element={<Navigate to="/workbench" replace />} />
          <Route path="/workbench" element={<WorkbenchPage />} />
          <Route path="/workbench/:sessionId" element={<WorkbenchPage />} />
          <Route element={<Layout />}>
            <Route path="/domains" element={<DomainsPage />} />
            <Route path="/tables" element={<TablesPage />} />
            <Route path="/joins" element={<JoinsPage />} />
            <Route path="/metrics" element={<MetricsPage />} />
            <Route path="/rules" element={<RulesPage />} />
            <Route path="/publish" element={<PublishPage />} />
          </Route>
          <Route path="*" element={<Navigate to="/workbench" replace />} />
        </Routes>
      </BrowserRouter>
    </QueryClientProvider>
  );
}
