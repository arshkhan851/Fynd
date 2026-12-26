import { SiteHeader } from "@/components/site-header";
import { PipelineList } from "@/components/pipeline-list";
export default function PipelinePage(){return <><SiteHeader/><PipelineList apiBaseUrl={process.env.API_BASE_URL??""}/></>;}
