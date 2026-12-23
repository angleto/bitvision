import { redirect } from "next/navigation";

/** The address older emails and copied links carry. The page a recipient
 *  reads is ``/info``; this route only takes them there. */
export default async function SharedLinkRedirect({
  params,
}: {
  params: Promise<{ token: string }>;
}) {
  const { token } = await params;
  redirect(`/shared/${encodeURIComponent(token)}/info`);
}
