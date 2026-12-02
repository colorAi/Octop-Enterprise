export * from "./types";

export {
  request,
  setAuthToken,
  getAuthToken,
  clearAuthToken,
  setRememberLoginPreference,
  getRememberLoginPreference,
  isSessionOnlyAuth,
  markSetupRequired,
  clearSetupRequired,
  isSetupRequiredKnown,
  SetupRequiredError,
} from "./request";

export { getApiUrl, getWsUrl } from "./config";

import { authApi } from "./modules/auth";
import { rootApi } from "./modules/root";
import { envsApi } from "./modules/env";
import { providerApi } from "./modules/provider";
import { agentApi } from "./modules/agent";
import { workspaceApi } from "./modules/workspace";
import { ollamaModelApi } from "./modules/ollamaModel";
import { onnxModelApi } from "./modules/onnxModel";
import { uploadApi } from "./modules/upload";
import { embeddingApi } from "./modules/embedding";
import { browserApi } from "./modules/browser";
import { terminalAiApi } from "./modules/terminalAi";
import { ssoApi } from "./modules/sso";
import { knowledgeBasesApi } from "./modules/knowledgeBases";

export const api = {
  // Root
  ...rootApi,

  // Auth
  ...authApi,
  ...ssoApi,

  // Knowledge bases
  ...knowledgeBasesApi,

  // ACP

  // Environment Variables
  ...envsApi,

  // Providers
  ...providerApi,

  // Agent
  ...agentApi,

  // Workspace
  ...workspaceApi,

  // Ollama Models
  ...ollamaModelApi,

  // ONNX local embedding service
  ...onnxModelApi,

  // Upload
  ...uploadApi,

  // Embedding
  ...embeddingApi,

  // Browser (Auth Handoff)
  ...browserApi,

  // Terminal AI
  ...terminalAiApi,
};

export default api;
