#  SPDX-License-Identifier: BSD-2-Clause
#
#  superseded_checks.rb
#  Part of NetDEF CI System
#
#  Copyright (c) 2026 by
#  Network Device Education Foundation, Inc. ("NetDEF")
#
#  frozen_string_literal: true

require_relative '../check'
require_relative '../../helpers/github_logger'

module Github
  module Build
    # Closes the stage checks an execution replaced by a newer commit left open at GitHub. The database alone
    # cannot tell them: a superseded setup closes its stages only there (OpenChecks.close_superseded), and a summary
    # refresh that loaded a stage before its cancellation can move its check run back to in_progress. So the open
    # check runs are read from GitHub, on the old commit only, and existing ones are completed, never created: on
    # a commit another execution also uses, the open checks may be that execution's.
    class SupersededChecks
      OPEN_STATUSES = %w[in_progress queued].freeze
      SWEEP_WINDOW = 2 * 60 * 60 # seconds: every watchdog run in this window checks the replaced execution again

      # Executions replaced within the window whose stages are already closed in the database. A replaced
      # execution still open there is left to the watchdog, which reads Bamboo and cancels it.
      def self.sweep(since: SWEEP_WINDOW.seconds.ago)
        CheckSuite.where(created_at: since..).where.not(bamboo_ci_ref: nil).to_a.sum do |newer|
          previous = previous_of(newer)
          next 0 if previous.nil? or previous.running?

          new(previous, newer).close
        end
      end

      def self.previous_of(newer)
        CheckSuite
          .where(pull_request_id: newer.pull_request_id, plan_id: newer.plan_id)
          .where.not(bamboo_ci_ref: nil)
          .where('id < ?', newer.id)
          .last
      end

      def initialize(check_suite, newer)
        @check_suite = check_suite
        @newer = newer
        @logger = GithubLogger.instance.create('github_build_action.log', Logger::INFO)
      end

      # Best effort: callers run it after their own work is saved. Returns how many check runs were closed.
      def close
        return 0 unless applicable?

        github = Github::Check.new(@check_suite)
        open_runs(github).count { |run| cancel(github, run) }
      rescue StandardError => e
        @logger.error("[#{self.class}] CheckSuite #{@check_suite.id}: #{e.class} #{e.message}")
        0
      end

      private

      def applicable?
        return false if @newer.nil? or @check_suite.commit_sha_ref == @newer.commit_sha_ref

        !commit_reused?
      end

      # GitHub lists check runs by repository and commit, not by pull request. So the open checks may belong to a
      # later execution of this pull request on the same commit (any plan, e.g. a rerun), or to any execution of
      # another pull request of the repository that shares the commit (e.g. the same branch opened twice).
      def commit_reused?
        CheckSuite
          .joins(:pull_request)
          .where(commit_sha_ref: @check_suite.commit_sha_ref, pull_requests: { repository: repository })
          .where('check_suites.id > :id OR check_suites.pull_request_id <> :pr',
                 id: @check_suite.id, pr: @check_suite.pull_request_id)
          .exists?
      end

      def open_runs(github)
        names = @check_suite.stages.map(&:check_run_name)

        OPEN_STATUSES.flat_map do |status|
          answer = PrometheusMetrics.track_github('list_check_runs') do
            github.check_runs_for_ref(repository, @check_suite.commit_sha_ref, status: status)
          end
          Array(answer[:check_runs]).select { |run| names.include?(run[:name]) }
        end
      end

      def cancel(github, run)
        closed = cancel_at_github(github, run).present?
        @logger.info("[#{self.class}] #{run[:name]} (#{run[:id]}) of #{@check_suite.bamboo_ci_ref} " \
                     "cancelled at GitHub: #{closed}")

        closed
      rescue StandardError => e
        @logger.error("[#{self.class}] #{run[:name]} (#{run[:id]}): #{e.class} #{e.message}")
        false
      end

      def cancel_at_github(github, run)
        PrometheusMetrics.track_github('cancel_superseded_check') { github.cancelled(run[:id], output(run[:name])) }
      end

      def output(name)
        url = "https://#{GitHubApp::Configuration.instance.ci_url}/browse/#{@newer.bamboo_ci_ref}"

        {
          title: "#{name.delete_prefix('[CI] ')} summary",
          summary: "This execution was cancelled due to a new commit or `ci:rerun`.\nNew execution: [#{url}](#{url})"
        }
      end

      def repository
        @check_suite.pull_request.repository
      end
    end
  end
end
