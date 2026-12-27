from job_hunter.agents.application import ApplicationAgent
from job_hunter.agents.application_review import ApplicationReviewAgent
from job_hunter.agents.company_research import CompanyWebsiteIntelligenceAgent
from job_hunter.agents.cv_matching import CVMatchingAgent
from job_hunter.agents.eligibility import IndiaEligibilityAgent
from job_hunter.agents.follow_up import FollowUpAgent
from job_hunter.agents.global_research import GlobalJobResearcher
from job_hunter.agents.outreach import RecruiterOutreachAgent
from job_hunter.agents.quality import QualityAssuranceAgent
from job_hunter.agents.reporting import ReportingAgent
from job_hunter.agents.resume_tailoring import ResumeTailoringAgent
from job_hunter.agents.startup_hunter import StartupHunterAgent

AGENT_SERVICES = {
    service.agent_name: service
    for service in (
        GlobalJobResearcher(),
        StartupHunterAgent(),
        CompanyWebsiteIntelligenceAgent(),
        IndiaEligibilityAgent(),
        CVMatchingAgent(),
        QualityAssuranceAgent(),
        ResumeTailoringAgent(),
        ApplicationAgent(),
        ApplicationReviewAgent(),
        RecruiterOutreachAgent(),
        FollowUpAgent(),
        ReportingAgent(),
    )
}

__all__ = ["AGENT_SERVICES"]
