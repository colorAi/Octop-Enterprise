import RemoteBrowserPage from "../RemoteBrowser";

export default function WorkbenchPage({
  isVisible = true,
}: {
  isVisible?: boolean;
}) {
  return <RemoteBrowserPage isVisible={isVisible} />;
}
