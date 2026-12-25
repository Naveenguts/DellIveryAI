import { BrowserRouter, Navigate, Route, Routes } from 'react-router-dom';
import { Layout } from './components/Layout.jsx';
import { ConversationDetailPage } from './pages/ConversationDetailPage.jsx';
import { ConversationsPage } from './pages/ConversationsPage.jsx';
import { CustomerChatDemoPage } from './pages/CustomerChatDemoPage.jsx';
import { DashboardPage } from './pages/DashboardPage.jsx';
import { NdrManagementPage } from './pages/NdrManagementPage.jsx';
import { ShipmentDetailPage } from './pages/ShipmentDetailPage.jsx';

export function App() {
  return (
    <BrowserRouter>
      <Routes>
        {/* Customer-facing chat demo uses its own WhatsApp-inspired layout */}
        <Route path="/demo/chat" element={<CustomerChatDemoPage />} />

        {/* Internal Operations Console routes */}
        <Route
          path="/*"
          element={
            <Layout>
              <Routes>
                <Route path="/" element={<DashboardPage />} />
                <Route path="/ndrs" element={<NdrManagementPage />} />
                <Route path="/shipments/:awb" element={<ShipmentDetailPage />} />
                <Route path="/conversations" element={<ConversationsPage />} />
                <Route
                  path="/conversations/:conversationId"
                  element={<ConversationDetailPage />}
                />
                <Route path="*" element={<Navigate to="/" replace />} />
              </Routes>
            </Layout>
          }
        />
      </Routes>
    </BrowserRouter>
  );
}

export default App;
